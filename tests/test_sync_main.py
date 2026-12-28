import json
import os
import subprocess
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

from scripts import sync_main as mirror


SOURCE, TARGET = mirror.SOURCE, mirror.TARGET
OLD, NEW, NEXT = "a" * 40, "b" * 40, "c" * 40
BLOCKED = 'GH013: Required status check "PR Agent - Review" is expected (HTTP 422)'


def review(**changes):
    return {"name": "PR Agent - Review", "id": 1, "app": {"id": 6141786},
            "status": "completed", "conclusion": "success", "head_sha": NEW, **changes}


class SyncMainTests(unittest.TestCase):
    def setUp(self):
        self.refs = {SOURCE: NEW, TARGET: OLD}
        self.pulls = []
        self.writes = []
        self.errors = []
        self.preexisting = []
        self.checks = []
        self.checked = []
        self.advance_during_check = False
        self.compare = "ahead"
        self.updated = None
        self.info = {name: {"full_name": name, "id": repo_id, "default_branch": "main",
                            "visibility": "public"} for name, repo_id in mirror.IDS.items()}
        self.info[SOURCE]["parent"] = {"id": mirror.IDS[TARGET]}
        for stub in (
            patch.dict(os.environ, GITHUB_REPOSITORY=SOURCE, GITHUB_REF="refs/heads/main",
                       GH_TOKEN="mirror", GITHUB_TOKEN="source"),
            patch.object(mirror.subprocess, "run", side_effect=self.github),
            patch.object(mirror.time, "sleep"),
            patch.object(mirror, "ATTEMPTS", 3),
        ):
            stub.start()
            self.addCleanup(stub.stop)

    def github(self, args, *, env, input, **kwargs):
        method, url = args[5:7]
        _, owner, project, *rest = url.split("/", 3)
        name = f"{owner}/{project}"
        path = rest[0] if rest else ""
        self.assertEqual(env["GH_TOKEN"], "source" if name == SOURCE else "mirror")
        self.assertNotIn("GITHUB_TOKEN", env)
        if method != "GET":
            self.assertEqual(name, TARGET)
            body = json.loads(input) if input else None
            self.writes.append((method, path, body))
        if not path:
            value = self.info[name]
        elif path == "git/ref/heads/main":
            value = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": self.refs[name]}}
        elif path.startswith("compare/"):
            self.assertEqual(path, f"compare/{self.refs[TARGET]}...{self.refs[SOURCE]}?per_page=1")
            value = {"status": self.compare, "merge_base_commit": {"sha": self.refs[TARGET]}}
        elif method == "PATCH" and path == "git/refs/heads/main":
            self.assertEqual(body, {"sha": self.refs[SOURCE], "force": False})
            if self.errors:
                return subprocess.CompletedProcess(args, 1, "", self.errors.pop(0))
            self.refs[TARGET] = body["sha"]
            if self.updated:
                self.refs[SOURCE] = self.updated
            value = {}
        elif path == "pulls?state=open&base=main&head=shiyi-work:main":
            for pr in self.pulls:
                pr["head"]["sha"] = self.refs[SOURCE]
            value = self.pulls
        elif method == "POST" and path == "pulls":
            self.assertEqual((body["head"], body["base"]), ("shiyi-work:main", "main"))
            value = {"number": 7, "head": {"ref": "main", "repo": self.info[SOURCE], "sha": self.refs[SOURCE]},
                     "base": {"ref": "main", "repo": self.info[TARGET]}}
            self.pulls.append(value)
        elif path.startswith("commits/"):
            self.assertEqual((name, method), (TARGET, "GET"))
            endpoint, query = path.split("?")
            self.assertEqual(endpoint, f"commits/{self.refs[SOURCE]}/check-runs")
            self.assertEqual(parse_qs(query), {"check_name": ["PR Agent - Review"], "app_id": ["6141786"],
                                              "filter": ["all"], "per_page": ["100"]})
            runs = self.preexisting
            if self.pulls:
                self.checked.append(self.refs[SOURCE])
                runs = self.checks.pop(0) if self.checks else [review()]
            value = {"total_count": len(runs), "check_runs": runs}
            if self.pulls and self.advance_during_check:
                self.refs[SOURCE] = NEXT
        elif method == "DELETE" and path == "releases/assets/7":
            return subprocess.CompletedProcess(args, 0, "", "")
        else:
            self.fail(f"未预期的 GitHub 操作 {method} {path}")
        return subprocess.CompletedProcess(args, 0, json.dumps(value), "")

    def test_follow_new_merge_then_noop(self):
        self.updated = NEXT
        self.assertEqual(mirror.sync(), NEXT)
        self.assertEqual(mirror.sync(), NEXT)
        self.assertEqual([body["sha"] for _, _, body in self.writes], [NEW, NEXT])

    def test_blocked_fast_forward_reuses_review_without_merging(self):
        self.errors = ["Required status check is expected (HTTP 422)"] * 2
        self.assertEqual(mirror.sync(), NEW)
        self.assertEqual([method for method, _, _ in self.writes], ["PATCH", "POST", "PATCH", "PATCH"])
        self.assertEqual(self.checked, [NEW, NEW])

    def test_no_patch_retry_for_missing_merge_candidate_or_different_app(self):
        self.errors = [BLOCKED]
        self.checks = [[], [review(head_sha=NEXT), review(app={"id": 123}), review(name="CI")]]
        with self.assertRaisesRegex(RuntimeError, "重试耗尽"):
            mirror.sync()
        self.assertEqual(self.checked, [NEW, NEW])
        self.assertEqual([method for method, _, _ in self.writes], ["PATCH", "POST"])
        self.assertEqual(self.refs[TARGET], OLD)

    def test_newest_run_must_finish_successfully_before_retry(self):
        self.errors = [BLOCKED]
        self.checks = [[review(id=2, status="in_progress", conclusion=None), review()], [review(id=2)]]
        self.assertEqual(mirror.sync(), NEW)
        self.assertEqual(self.checked, [NEW, NEW])
        self.assertEqual([method for method, _, _ in self.writes], ["PATCH", "POST", "PATCH"])

    def test_rerun_recovers_open_pr_review_before_first_patch(self):
        self.errors = [BLOCKED]
        self.checks = [[], []]
        with self.assertRaisesRegex(RuntimeError, "重试耗尽"):
            mirror.sync()
        self.assertEqual([method for method, _, _ in self.writes], ["PATCH", "POST"])
        self.writes.clear()
        # 服务端此时会接受 PATCH，脚本仍必须先核验已有同步 PR 的原提交。
        for result in ("skipped", "neutral"):
            self.checks = [[review(), review(id=2, conclusion=result)]]
            with self.assertRaisesRegex(RuntimeError, result):
                mirror.sync()
            self.assertEqual(self.refs[TARGET], OLD)
            self.assertFalse(self.writes)
        self.checks = [[review(id=3)]]
        self.assertEqual(mirror.sync(), NEW)
        self.assertEqual([method for method, _, _ in self.writes], ["PATCH"])

    def test_existing_review_also_checked_without_open_pr(self):
        self.preexisting = [review(id=2, conclusion="skipped"), review()]
        with self.assertRaisesRegex(RuntimeError, "skipped"):
            mirror.sync()
        self.assertFalse(self.writes)
        self.assertEqual(self.refs[TARGET], OLD)

    def test_latest_failure_stops_without_retrying_patch(self):
        self.errors = [BLOCKED]
        self.checks = [[review(), review(id=2, conclusion="failure")]]
        with self.assertRaisesRegex(RuntimeError, "PR Agent - Review 未通过.*failure"):
            mirror.sync()
        self.assertEqual(self.checked, [NEW])
        self.assertEqual([method for method, _, _ in self.writes], ["PATCH", "POST"])
        self.assertEqual(self.refs[TARGET], OLD)

    def test_signature_rule_is_not_a_request_for_status_checks(self):
        self.errors = ["GH013: Commits must have verified signatures (HTTP 422)"]
        with self.assertRaisesRegex(RuntimeError, "GH013"):
            mirror.sync()
        self.assertEqual([method for method, _, _ in self.writes], ["PATCH"])
        self.assertFalse(self.pulls)
        self.assertEqual(self.refs[TARGET], OLD)

    def test_follow_moved_head_and_require_fresh_check(self):
        self.errors = [BLOCKED]
        self.advance_during_check = True
        self.checks = [[review()], [review(head_sha=NEXT)]]
        self.assertEqual(mirror.sync(), NEXT)
        self.assertEqual(self.checked, [NEW, NEXT])
        self.assertEqual([body["sha"] for method, _, body in self.writes if method == "PATCH"], [NEW, NEXT])

    def test_delete_asset_accepts_empty_no_content_response(self):
        self.assertIsNone(mirror.api(TARGET, "/releases/assets/7", "DELETE"))

    def test_permission_denied_never_opens_pr_or_discloses_response(self):
        self.errors = ["forbidden private detail (HTTP 403)"]
        with self.assertRaisesRegex(RuntimeError, "HTTP 403") as error:
            mirror.sync()
        self.assertNotIn("private detail", str(error.exception))
        self.assertFalse(self.pulls)

    def test_transient_errors_bounded(self):
        self.errors = ["retry (HTTP 503)"] * 5
        with self.assertRaisesRegex(RuntimeError, "重试耗尽"):
            mirror.sync()
        self.assertEqual(len(self.writes), 3)
        self.assertFalse(self.pulls)

    def test_stop_before_writing_on_divergence_or_identity_mismatch(self):
        for self.compare in ("behind", "diverged"):
            with self.assertRaisesRegex(RuntimeError, "无法快进"):
                mirror.sync()
        for repo, field, bad in ((TARGET, "id", 0), (SOURCE, "parent", None),
                                 (SOURCE, "visibility", "private"), (TARGET, "visibility", "private")):
            with patch.dict(self.info[repo], {field: bad}), self.assertRaisesRegex(RuntimeError, "身份"):
                mirror.sync()
        with patch.dict(os.environ, GITHUB_REPOSITORY=TARGET), self.assertRaises(RuntimeError):
            mirror.sync()
        self.assertFalse(self.writes)
