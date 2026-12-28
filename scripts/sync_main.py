#!/usr/bin/env python3
"""从组织 main 快进个人镜像。仅 GitHub 服务器有权判定是否允许更新。"""

import json
import os
import re
import subprocess
import time
from urllib.parse import urlencode


SOURCE = "shiyi-work/duankou"
TARGET = "shiyi-log/duankou"
IDS = {SOURCE: 1503368162, TARGET: 1447253309}
ATTEMPTS = 20
REVIEW_NAME = "PR Agent - Review"
REVIEW_APP = 6141786


class Retry(Exception):
    """重新读取两端，处理请求结果不明、并发更新和等待检查。"""


class ChecksRequired(Exception):
    """目标 main 需要状态检查。"""


def api(repo, path="", method="GET", **body):
    token = os.environ["GITHUB_TOKEN" if repo == SOURCE else "GH_TOKEN"]
    args = ["gh", "api", "--hostname", "github.com", "-X", method, f"repos/{repo}{path}"]
    if body:
        args.extend(["--input", "-"])
    try:
        result = subprocess.run(
            args, env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "GH_TOKEN": token},
            input=json.dumps(body) if body else None, text=True, capture_output=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        raise Retry("GitHub 请求超时") from None
    if result.returncode:
        message = (result.stdout + result.stderr).lower()
        if (repo == TARGET and path == "/git/refs/heads/main" and method == "PATCH"
                and re.search(r"\brequired status checks?\b", message)):
            raise ChecksRequired
        if "gh013" in message:
            raise RuntimeError(f"{repo} 仓库规则拒绝更新，请核对 GH013 限制")
        status = re.search(r"http (\d{3})", message)
        code = status.group(1) if status else "未知"
        reason = f"GitHub {method} {repo}{path} 请求失败，HTTP {code}"
        if code in {"409", "429", "500", "502", "503", "504", "未知"}:
            raise Retry(reason)
        raise RuntimeError(reason)
    if method == "DELETE" and not result.stdout.strip():  # GitHub 删除附件返回 204。
        return None
    return json.loads(result.stdout)


def tip(repo):
    info = api(repo)
    if (info["id"] != IDS[repo] or info["full_name"] != repo or info["visibility"] != "public"
            or info["default_branch"] != "main"
            or (repo == SOURCE and (info.get("parent") or {}).get("id") != IDS[TARGET])):
        raise RuntimeError(f"{repo} 身份、可见范围、默认分支或 Fork 关系不符")
    ref = api(repo, "/git/ref/heads/main")
    obj = ref["object"]
    if ref["ref"] != "refs/heads/main" or obj["type"] != "commit" or not re.fullmatch("[0-9a-f]{40}", obj["sha"]):
        raise RuntimeError(f"{repo} main 引用无效")
    return obj["sha"]


def ensure_review(new, create):
    # 补跑时恢复同步 PR 的检查要求。只在服务器明确要求状态检查后新建 PR。
    pulls = api(TARGET, "/pulls?state=open&base=main&head=shiyi-work:main")
    if not pulls and create:
        pulls = [api(
            TARGET, "/pulls", "POST", head="shiyi-work:main", base="main",
            title="核验组织 main 的镜像快进",
            body="仅用于触发个人仓库必需检查。请勿点合并，检查通过后工作流将直接快进到组织原提交。",
            maintainer_can_modify=False,
        )]
    for pr in pulls:
        for side, repo in (("base", TARGET), ("head", SOURCE)):
            if pr[side]["repo"]["id"] != IDS[repo] or pr[side]["ref"] != "main":
                raise RuntimeError("镜像 PR 来源或目标不符")
        if pr["head"]["sha"] != new:
            raise Retry("同步 PR 的 head 已变化，重新核对组织 main")

    # PR 只触发检查。必须核对个人仓库原提交，不能用 PR 合并候选的结果替代。
    query = urlencode({"check_name": REVIEW_NAME, "app_id": REVIEW_APP, "filter": "all", "per_page": 100})
    checks = api(TARGET, f"/commits/{new}/check-runs?{query}")
    runs = checks["check_runs"]
    if checks["total_count"] > len(runs):
        raise RuntimeError(f"{new} 检查结果不完整，无法确认最新审查")
    if not pulls and not runs:
        return  # 没有同步 PR 或既有审查，交由服务端判定是否需要检查。
    matches = (run for run in runs if run["head_sha"] == new and run["name"] == REVIEW_NAME
               and (run.get("app") or {}).get("id") == REVIEW_APP)
    latest = max(matches, key=lambda run: run["id"], default=None)
    if not latest or latest["status"] != "completed":
        raise Retry(f"等待 {TARGET} 原提交 {new} 的 {REVIEW_NAME}")
    if tip(SOURCE) != new:
        raise Retry("等待检查期间组织 main 已更新")
    if latest["conclusion"] != "success":
        raise RuntimeError(f"{new} 的 {REVIEW_NAME} 未通过，结果为 {latest['conclusion']}")


def sync():
    if os.getenv("GITHUB_REPOSITORY") != SOURCE or os.getenv("GITHUB_REF") != "refs/heads/main":
        raise RuntimeError("只能从组织仓库 main 执行")
    if not os.getenv("GH_TOKEN") or not os.getenv("GITHUB_TOKEN"):
        raise RuntimeError("缺少镜像令牌或组织读取令牌")
    review_required = False
    for attempt in range(ATTEMPTS):
        try:
            old, new = tip(TARGET), tip(SOURCE)
            if old == new:
                print(f"两端 main 一致 {new}")
                return new
            diff = api(TARGET, f"/compare/{old}...{new}?per_page=1")
            if diff["status"] != "ahead" or diff["merge_base_commit"]["sha"] != old:
                raise RuntimeError(f"无法快进，个人 {old}，组织 {new}。请核对分叉")
            ensure_review(new, create=review_required)
            # 两端同属一个 Fork 网络。由服务器再次验证快进条件，防止比较后并发写入。
            try:
                api(TARGET, "/git/refs/heads/main", "PATCH", sha=new, force=False)
            except ChecksRequired:
                review_required = True
                raise Retry("保护规则尚未放行快进") from None
            # 重新读取实际引用，同时跟进运行期间发生的新合并。
            if tip(TARGET) == tip(SOURCE) == new:
                print(f"镜像快进并核验成功 {new}")
                return new
            raise Retry("同步期间 main 已变化")
        except Retry as error:
            print(f"第 {attempt + 1} 次同步未完成，{error}", flush=True)
            if attempt + 1 < ATTEMPTS:
                time.sleep(18)
    raise RuntimeError("镜像同步重试耗尽，请检查保护规则和 PR 状态后单独补跑")


if __name__ == "__main__":
    try:
        sync()
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None
