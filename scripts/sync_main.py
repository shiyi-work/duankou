#!/usr/bin/env python3
"""从组织 main 快进个人镜像。仅 GitHub 服务器有权判定是否允许更新。"""

import json
import os
import re
import subprocess
import time


SOURCE = "shiyi-work/duankou"
TARGET = "shiyi-log/duankou"
IDS = {SOURCE: 1503368162, TARGET: 1447253309}
ATTEMPTS = 20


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
        if method == "PATCH" and "required status check" in message:
            raise ChecksRequired
        status = re.search(r"http (\d{3})", message)
        code = status.group(1) if status else "未知"
        reason = f"GitHub {method} {repo}{path} 请求失败，HTTP {code}"
        if code in {"409", "429", "500", "502", "503", "504", "未知"}:
            raise Retry(reason)
        raise RuntimeError(reason)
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


def ensure_review():
    pulls = api(TARGET, "/pulls?state=open&base=main&head=shiyi-work:main")
    if not pulls:
        pulls = [api(
            TARGET, "/pulls", "POST", head="shiyi-work:main", base="main",
            title="核验组织 main 的镜像快进",
            body="仅用于触发个人仓库必需检查。请勿点合并，检查通过后工作流将直接快进到组织原提交。",
            maintainer_can_modify=False,
        )]
    pr = pulls[0]
    for side, repo in (("base", TARGET), ("head", SOURCE)):
        if pr[side]["repo"]["id"] != IDS[repo] or pr[side]["ref"] != "main":
            raise RuntimeError("镜像 PR 来源或目标不符")
    print(f"等待 {TARGET} PR #{pr['number']} 的必需检查", flush=True)


def sync():
    if os.getenv("GITHUB_REPOSITORY") != SOURCE or os.getenv("GITHUB_REF") != "refs/heads/main":
        raise RuntimeError("只能从组织仓库 main 执行")
    if not os.getenv("GH_TOKEN") or not os.getenv("GITHUB_TOKEN"):
        raise RuntimeError("缺少镜像令牌或组织读取令牌")
    for attempt in range(ATTEMPTS):
        try:
            old, new = tip(TARGET), tip(SOURCE)
            if old == new:
                print(f"两端 main 一致 {new}")
                return new
            diff = api(TARGET, f"/compare/{old}...{new}?per_page=1")
            if diff["status"] != "ahead" or diff["merge_base_commit"]["sha"] != old:
                raise RuntimeError(f"无法快进，个人 {old}，组织 {new}。请核对分叉")
            # 两端同属一个 Fork 网络。由服务器再次验证快进条件，防止比较后并发写入。
            try:
                api(TARGET, "/git/refs/heads/main", "PATCH", sha=new, force=False)
            except ChecksRequired:
                ensure_review()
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
