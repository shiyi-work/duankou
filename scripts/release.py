"""按组织 main 的完整 SHA 发布稳定版，镜像只下载已发布的文件。"""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from scripts.package_release import PROJECT, REPOSITORY, VERSION_PATTERN, build_release
from scripts.sync_main import SOURCE, TARGET, Retry, api, tip


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def git(*args):
    return subprocess.check_output(["git", *args], text=True, timeout=60).strip()


def tag_object(repo, tag, revision):
    """同时核对原始对象和剥离附注后的提交。网络错误不视作标签缺失。"""
    ref = f"refs/tags/{tag}"
    lines = git("ls-remote", f"https://github.com/{repo}.git", ref, ref + "^{}")
    refs = {name: oid for oid, name in (line.split() for line in lines.splitlines())}
    if not refs:
        return None
    require(ref in refs and refs.get(ref + "^{}", refs[ref]) == revision, f"{repo} 标签提交不符")
    return refs[ref]


def releases(repo):
    # 按标签查询的公开接口会漏掉草稿。列出当前身份可见的全部发行记录。
    page = 1
    while True:
        records = api(repo, f"/releases?per_page=100&page={page}")
        yield from records
        if len(records) < 100:
            return
        page += 1


def release(repo, tag):
    return next((record for record in releases(repo) if record["tag_name"] == tag), None)


def make_latest(repo, tag):
    """补旧版时不改变 Latest。镜像只允许组织当前最新版成为 Latest。"""
    if repo == TARGET and api(SOURCE, "/releases/latest")["tag_name"] != tag:
        return "false"
    version = tuple(map(int, tag[1:].split(".")))
    for record in releases(repo):
        if record["draft"] or record["prerelease"]:
            continue
        existing = record["tag_name"]
        if not re.fullmatch("v" + VERSION_PATTERN, existing):
            return "false"
        if tuple(map(int, existing[1:].split("."))) > version:
            return "false"
    return "true"


def notes(tag, revision):
    changelog = git("show", f"{revision}:CHANGELOG.md")
    sections = re.split(r"^## ", changelog, flags=re.MULTILINE)
    matches = []
    for section in sections[1:]:
        title, _, body = section.partition("\n")
        if title.split(maxsplit=1)[:1] == [tag]:
            matches.append(body.strip())
    require(len(matches) == 1 and matches[0], "缺少唯一的版本变更说明")
    return {"name": f"本地端口管理器 {tag}", "body": matches[0], "prerelease": False}


def names(tag):
    return f"duankou-python-{tag[1:]}.tar.gz", f"duankou-{tag}-source.zip"


def filenames(tag):
    package, archive = names(tag)
    return {package, archive, archive + ".sha256", "manifest.json", "SHA256SUMS"}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def verify(files, tag, revision):
    require(set(files) == filenames(tag), "发布附件清单不符")
    package, archive = names(tag)
    for asset, sums in ((package, "SHA256SUMS"), (archive, archive + ".sha256")):
        expected = f"{digest(files[asset])}  {asset}\n".encode()
        require(files[sums] == expected, f"{asset} 校验值不符")
    manifest = json.loads(files["manifest.json"])
    item = manifest["assets"]["python"]
    require(
        manifest["project"] == PROJECT and manifest["repository"] == REPOSITORY
        and manifest["tag"] == tag and manifest["revision"] == revision and manifest["version"] == tag[1:]
        and manifest["draft"] is False and manifest["prerelease"] is False
        and item["name"] == package and item["size"] == len(files[package])
        and item["sha256"] == digest(files[package])
        and manifest["checksums"]["entries"] == {package: item["sha256"]}
        and manifest["checksums"]["sha256"] == digest(files["SHA256SUMS"]),
        "发行清单与锁定版本、提交或附件不符",
    )


def build(tag, revision, directory):
    build_release(Path.cwd(), revision, directory, tag)
    _, archive = names(tag)
    path = directory / archive
    git("archive", "--format=zip", f"--prefix=duankou-{tag}/", "-o", str(path), revision)
    (directory / (archive + ".sha256")).write_bytes(f"{digest(path.read_bytes())}  {archive}\n".encode())
    verify({p.name: p.read_bytes() for p in directory.iterdir()}, tag, revision)


def gh(repo, *args):
    token = os.environ["GITHUB_TOKEN" if repo == SOURCE else "GH_TOKEN"]
    env = {"HOME": os.environ["HOME"], "PATH": os.environ["PATH"], "GH_TOKEN": token}
    try:
        return subprocess.check_output(["gh", *args], env=env, timeout=90)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise Retry(f"{repo} 附件传输中断") from exc


def fetch(repo, record, tag):
    files = {}
    for asset in record["assets"]:
        name = asset["name"]
        require(name in filenames(tag) and name not in files and asset["state"] == "uploaded",
                f"{repo} 附件名称重复、未知或上传未完成")
        data = gh(repo, "api", f"repos/{repo}/releases/assets/{int(asset['id'])}",
                  "-H", "Accept: application/octet-stream")
        require(asset["size"] == len(data) and asset.get("digest") in (None, "sha256:" + digest(data)),
                f"{repo} {name} 下载校验失败")
        files[name] = data
    return files


def metadata(record):
    return {key: record[key] for key in ("name", "body", "prerelease")}


def resume_draft(repo, record, tag, revision, oid, details, files):
    """仅清除 GitHub 上传失败后留下的空占位。绝不替换已上传文件。"""
    assets = record["assets"]
    names_seen = {asset["name"] for asset in assets}
    require(len(names_seen) == len(assets) and names_seen <= files.keys(), "草稿附件重复或未知")
    pending = [a for a in assets if a["state"] != "uploaded"]
    if not pending:
        return record
    require(record["draft"] and all(a["state"] == "starter" and a["size"] == 0 for a in pending),
            "拒绝删除非空或状态未知的附件")
    complete = dict(record, assets=[a for a in assets if a["state"] == "uploaded"])
    require(all(files[name] == data for name, data in fetch(repo, complete, tag).items()),
            "草稿已有附件内容不符")
    for asset in pending:
        fresh = release(repo, tag)
        require(fresh and fresh["draft"] and fresh["id"] == record["id"] and metadata(fresh) == details
                and tag_object(repo, tag, revision) == oid and asset in fresh["assets"],
                "草稿或待恢复的空附件发生变化")
        api(repo, f"/releases/assets/{int(asset['id'])}", "DELETE")
    return complete


def verify_main(repo, revision):
    """锁定提交须仍在组织主线上。进行镜像时两端还须同步。"""
    head = tip(SOURCE)
    if head != revision:
        comparison = api(SOURCE, f"/compare/{revision}...{head}?per_page=1")
        require(comparison["status"] == "ahead" and comparison["merge_base_commit"]["sha"] == revision,
                "锁定提交已不在组织 main 历史中")
    if repo == TARGET:
        require(head == tip(TARGET), "主分支未同步，请补跑同步")


def verify_source(tag, revision, oid, source_id, details, files):
    record = release(SOURCE, tag)
    require(record and record["id"] == source_id and not record["draft"] and metadata(record) == details
            and tag_object(SOURCE, tag, revision) == oid and fetch(SOURCE, record, tag) == files,
            "同步期间组织发行已变化，请重新核对")


def publish(repo, tag, revision, oid, details, directory, source_id=None):
    """同一版本只补草稿缺失项。已有标签、说明、附件均不得覆盖。"""
    files = {p.name: p.read_bytes() for p in directory.iterdir()}
    verify(files, tag, revision)
    if repo == TARGET:
        require(source_id is not None, "缺少组织发行编号")
    verify_main(repo, revision)
    record = release(repo, tag)
    if record:
        require(metadata(record) == details, f"{repo} 发行说明或预发布状态不符")
    current = tag_object(repo, tag, revision)
    if current is None:
        require(not record, "已有发行但标签缺失，停止自动修复")
        # 两个仓库在同一 Fork 网络。直接引用原对象，保留附注及签名。
        api(repo, "/git/refs", "POST", ref=f"refs/tags/{tag}", sha=oid)
    require(tag_object(repo, tag, revision) == oid, f"{repo} 标签对象不符")
    if not record:
        record = api(repo, "/releases", "POST", tag_name=tag, target_commitish=revision, draft=True, **details)
    if record["draft"]:
        record = resume_draft(repo, record, tag, revision, oid, details, files)
    present = fetch(repo, record, tag)
    require(all(files[n] == data for n, data in present.items()), f"{repo} 已有附件内容不符")
    if record["draft"]:
        for name in sorted(files.keys() - present.keys()):
            gh(repo, "release", "upload", tag, str(directory / name), "--repo", repo)
        fresh = release(repo, tag)
        require(fresh["id"] == record["id"] and fresh["draft"] and metadata(fresh) == details
                and fetch(repo, fresh, tag) == files, "草稿或附件校验失败")
        if repo == TARGET:
            verify_source(tag, revision, oid, source_id, details, files)
        latest = make_latest(repo, tag)
        require(tag_object(repo, tag, revision) == oid, "发布前标签发生变化")
        verify_main(repo, revision)
        api(repo, f"/releases/{record['id']}", "PATCH", draft=False, make_latest=latest)
    final = release(repo, tag)
    require(final["id"] == record["id"] and not final["draft"] and metadata(final) == details
            and fetch(repo, final, tag) == files and tag_object(repo, tag, revision) == oid,
            f"{repo} 发布后核验未通过")
    if repo == TARGET:
        verify_source(tag, revision, oid, source_id, details, files)
    verify_main(repo, revision)
    print(final["html_url"], tag, revision, oid)
    for name in sorted(files):
        print(digest(files[name]), name)


def run(step, tag, revision, directory):
    require(os.getenv("GITHUB_REPOSITORY") == SOURCE and os.getenv("GITHUB_REF") == "refs/heads/main",
            "只允许从组织 main 运行")
    require(re.fullmatch("v" + VERSION_PATTERN, tag) and re.fullmatch("[0-9a-f]{40}", revision),
            "需要稳定版标签和完整的小写 SHA")
    require(git("rev-parse", "HEAD") == os.environ["GITHUB_SHA"], "工作区提交与触发提交不一致")
    operation = os.getenv("OPERATION") if step == "gate" else step
    require(operation in ("publish", "build", "mirror"), "未知操作")
    if operation != "mirror":
        require(revision == os.environ["GITHUB_SHA"], "必须锁定触发工作流的 main 提交")
    else:
        git("merge-base", "--is-ancestor", revision, "HEAD")
    require("v" + git("show", f"{revision}:VERSION") == tag, "VERSION 与标签不一致")
    if step == "build":
        build(tag, revision, directory)
        return

    if step == "gate":
        head = tip(SOURCE)
        oid = tag_object(SOURCE, tag, revision)
        record = release(SOURCE, tag)
        if operation == "publish":
            require(head == revision, "组织 main 已更新，请重新核对发布提交")
            require(not oid and not record and not tag_object(TARGET, tag, revision),
                    "已有标签或发行，请重跑原工作流失败的作业或仅补同步")
            notes(tag, revision)
        else:
            require(oid and record and not record["draft"], "组织版本尚未发布")
    elif step == "publish":
        publish(SOURCE, tag, revision, revision, notes(tag, revision), directory)
    elif step == "mirror":
        verify_main(TARGET, revision)
        oid = tag_object(SOURCE, tag, revision)
        record = release(SOURCE, tag)
        require(oid and record and not record["draft"], "组织版本尚未发布")
        require(record["prerelease"] is False, "只允许同步已发布的稳定版")
        files = fetch(SOURCE, record, tag)
        verify(files, tag, revision)
        directory.mkdir(exist_ok=True)
        for name, data in files.items():
            (directory / name).write_bytes(data)
        publish(TARGET, tag, revision, oid, metadata(record), directory, record["id"])


if __name__ == "__main__":
    for attempt in range(3):
        try:
            run(sys.argv[1], os.environ["RELEASE_TAG"], os.environ["REVISION"], Path("dist"))
            break
        except Retry as error:
            if attempt == 2:
                raise SystemExit(f"请求重试耗尽，{error}") from None
            time.sleep(5 * (attempt + 1))
