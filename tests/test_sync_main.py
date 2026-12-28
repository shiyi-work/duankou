import json
import os
import subprocess
import unittest
from unittest.mock import patch

from scripts import sync_main as mirror


SOURCE, TARGET = mirror.SOURCE, mirror.TARGET
OLD, NEW, NEXT = "a" * 40, "b" * 40, "c" * 40


class SyncMainTests(unittest.TestCase):
    def setUp(self):
        self.refs = {SOURCE: NEW, TARGET: OLD}
        self.pulls = []
        self.writes = []
        self.errors = []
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
            body = json.loads(input)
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
            value = self.pulls
        elif method == "POST" and path == "pulls":
            self.assertEqual((body["head"], body["base"]), ("shiyi-work:main", "main"))
            value = {"number": 7, "head": {"ref": "main", "repo": self.info[SOURCE]},
                     "base": {"ref": "main", "repo": self.info[TARGET]}}
            self.pulls.append(value)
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
