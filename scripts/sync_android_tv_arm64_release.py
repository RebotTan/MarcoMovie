#!/usr/bin/env python3
"""Sync upstream Android TV releases and trigger this fork's arm64-only TV release build."""

from datetime import datetime, timezone
from pathlib import Path
import fcntl
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
UPSTREAM_REPO = "Pilipala9919/MarcoMovie"
UPSTREAM_URL = "https://github.com/" + UPSTREAM_REPO + ".git"
FORK_REPO = "RebotTan/MarcoMovie"
WORKFLOW = "publish-android-release.yml"
STATE_FILE = Path.home() / ".local/state/marcomovie-android-tv-arm64-sync.json"
LOG_FILE = Path.home() / "Library/Logs/marcomovie-android-tv-arm64-sync.log"
LOCK_FILE = Path.home() / ".local/state/marcomovie-android-tv-arm64-sync.lock"
EDITION_FILE = "android-tv/edition-versions.json"
FORBIDDEN_NOTES_TERMS = ("远程公告", "远程弹窗", "强锁", "强升", "门禁", "不可关闭", "RemoteNotice", "notice.json")
GIT_IDENTITY = ["-c", "user.name=Pilipala", "-c", "user.email=Pilipala@users.noreply.github.com"]


def log(message):
    line = "{} {}".format(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), message)
    print(line, flush=True)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def run(cmd, timeout=120, check=False):
    result = subprocess.run(
        [str(part) for part in cmd], cwd=str(ROOT), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )
    if check and result.returncode != 0:
        raise RuntimeError("{} failed ({}): {}".format(" ".join(str(p) for p in cmd), result.returncode, (result.stderr or result.stdout).strip()))
    return result


def git(*args, timeout=120, check=False):
    return run(["git", *args], timeout=timeout, check=check)


def github_token():
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        value = os.environ.get(name)
        if value:
            return value.strip()
    payload = "protocol=https\nhost=github.com\n\n"
    try:
        result = subprocess.run(["git", "credential", "fill"], input=payload, cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    except Exception:
        return None
    for line in result.stdout.splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1].strip()
    return None


def api_json(url, token, method="GET", body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Accept", "application/vnd.github+json")
    if token:
        request.add_header("Authorization", "Bearer " + token)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read()
        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))


def parse_version(text):
    parts = tuple(int(part) for part in text.split("."))
    if len(parts) != 3:
        raise ValueError("Invalid version: " + text)
    return parts


def format_version(parts):
    return ".".join(str(part) for part in parts)


def bump_patch(parts):
    return (parts[0], parts[1], parts[2] + 1)


def latest_upstream_tv_release(token):
    best = None
    for page in range(1, 6):
        url = "https://api.github.com/repos/{}/releases?per_page=100&page={}".format(UPSTREAM_REPO, page)
        releases = api_json(url, token)
        if not releases:
            break
        for release in releases:
            tag = release.get("tag_name", "")
            if release.get("draft") or not tag.startswith("android-tv-v"):
                continue
            version = tag[len("android-tv-v"):]
            if not re.fullmatch(r"\d+\.\d+\.\d+", version):
                continue
            if best is None or parse_version(version) > parse_version(best["version"]):
                best = {
                    "tag": tag,
                    "version": version,
                    "body": release.get("body") or "",
                    "url": release.get("html_url") or "",
                    "target": release.get("target_commitish") or "",
                    "published_at": release.get("published_at") or "",
                }
        if len(releases) < 100:
            break
    return best


def load_state():
    if not STATE_FILE.exists():
        return {}
    return json.loads(STATE_FILE.read_text(encoding="utf-8"))


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_edition_from(text):
    data = json.loads(text)
    meta = data.get("android-tv", {})
    return str(meta.get("versionName")), int(meta.get("versionCode"))


def current_edition(path=EDITION_FILE):
    return read_edition_from((ROOT / path).read_text(encoding="utf-8"))


def ensure_repo_ready():
    branch = git("rev-parse", "--abbrev-ref", "HEAD", check=True).stdout.strip()
    if branch != "main":
        raise RuntimeError("当前分支是 {}，需要先在 main 上运行".format(branch))
    dirty = git("status", "--porcelain", check=True).stdout.strip()
    if dirty:
        raise RuntimeError("工作区存在未提交改动，已中止:\n" + dirty)
    git("fetch", "origin", "main", check=True)
    local = git("rev-parse", "main", check=True).stdout.strip()
    remote = git("rev-parse", "origin/main", check=True).stdout.strip()
    if local != remote:
        anc = git("merge-base", "--is-ancestor", remote, local)
        if anc.returncode != 0:
            raise RuntimeError("本地 main 与 origin/main 分叉，需人工处理")
    remotes = git("remote", check=True).stdout.split()
    if "upstream" not in remotes:
        git("remote", "add", "upstream", UPSTREAM_URL, check=True)
    if (ROOT / ".git/shallow").exists():
        git("fetch", "--unshallow", "upstream", check=True, timeout=600)
    git("fetch", "upstream", "main", "--tags", check=True, timeout=300)


def is_ancestor(commit, ref):
    return git("merge-base", "--is-ancestor", commit, ref).returncode == 0


def build_release_notes(version, code, upstream):
    today = datetime.now().strftime("%Y-%m-%d")
    body = upstream["body"].strip()
    if any(term in body for term in FORBIDDEN_NOTES_TERMS):
        body = "上游发布说明见 [{}]({})。".format(upstream["tag"], upstream["url"])
    if not body:
        body = "同步上游 [{}]({}) 发布内容。".format(upstream["tag"], upstream["url"])
    return (
        "# Marco Movie Android TV {}\n\n"
        "发布日期：{} · 版本代码 `{}` · 适用于 Android 6.0 及以上的 **64 位 ARM** 安卓电视与盒子（`arm64-v8a`）。"
        "沿用正式签名，64 位设备可从现有正式版无缝覆盖升级并保留本地配置、账号与收藏；安卓手机和平板不使用此安装包。"
        "应用不内置任何影视资源。\n\n"
        "## 核心更新\n\n"
        "本版本同步上游 [`{}`]({}) 发布内容，并仅打包 64 位 ARM 原生库：\n\n"
        "{}\n\n"
        "## 架构说明\n\n"
        "- 本安装包仅包含 `arm64-v8a` 原生库，不包含 `armeabi-v7a` 32 位库；32 位电视/盒子无法安装或升级本版本。\n"
    ).format(version, today, code, upstream["tag"], upstream["url"], body)


def resolve_conflicts_or_abort():
    unmerged = [line.strip() for line in git("diff", "--name-only", "--diff-filter=U").stdout.splitlines() if line.strip()]
    if not unmerged:
        return False
    if set(unmerged) != {EDITION_FILE}:
        git("merge", "--abort")
        raise RuntimeError("上游合并存在冲突: " + ", ".join(unmerged))
    return True


def upgrade_edition(upstream_version, upstream_code, state):
    fork_version, fork_code = current_edition()
    old_meta = json.loads((ROOT / EDITION_FILE).read_text(encoding="utf-8"))
    candidates = [parse_version(fork_version), parse_version(upstream_version)]
    last_fork = state.get("last_fork_version")
    if last_fork:
        candidates.append(parse_version(last_fork))
    new_version = format_version(bump_patch(max(candidates)))
    new_code = max(fork_code, upstream_code, int(state.get("last_fork_version_code") or 0)) + 1
    old_meta.setdefault("android-tv", {})
    old_meta["android-tv"]["versionName"] = new_version
    old_meta["android-tv"]["versionCode"] = new_code
    (ROOT / EDITION_FILE).write_text(json.dumps(old_meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return new_version, new_code


def prepare_release(upstream, state):
    merge = git("merge", "--no-commit", "--no-edit", "upstream/main")
    if merge.returncode != 0:
        if not resolve_conflicts_or_abort():
            git("merge", "--abort")
            raise RuntimeError("合并上游失败: " + (merge.stderr or merge.stdout).strip())
    upstream_text = git("show", "upstream/main:" + EDITION_FILE, check=True).stdout
    upstream_version, upstream_code = read_edition_from(upstream_text)
    version, code = upgrade_edition(upstream_version, upstream_code, state)
    notes_path = ROOT / "docs/releases/android-tv-v{}.md".format(version)
    notes_path.parent.mkdir(parents=True, exist_ok=True)
    notes_path.write_text(build_release_notes(version, code, upstream), encoding="utf-8")
    git("add", EDITION_FILE, str(notes_path), check=True)
    git(*GIT_IDENTITY, "commit", "-m", "release(android-tv): v{} ({}) arm64-only from upstream {}".format(version, code, upstream["tag"]), check=True)
    return version, code


def dispatch_release(token, version, code):
    url = "https://api.github.com/repos/{}/actions/workflows/{}/dispatches".format(FORK_REPO, WORKFLOW)
    body = {
        "ref": "main",
        "inputs": {
            "platforms": "tv",
            "draft": "false",
            "delay_hours": "0",
            "run_tests": "true",
            "artifact_only": "false",
        },
    }
    api_json(url, token, method="POST", body=body)
    log("已触发 {} 的 {}（android-tv v{} / {}）".format(FORK_REPO, WORKFLOW, version, code))

def has_release_secret(token):
    url = "https://api.github.com/repos/{}/actions/secrets?per_page=100".format(FORK_REPO)
    try:
        data = api_json(url, token)
    except Exception:
        return False
    return any(item.get("name") == "ANDROID_RELEASE_KEYSTORE_B64" for item in (data or {}).get("secrets", []))
def main():
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log("已有同步任务在运行，跳过")
            return 0

        token = github_token()
        if not token:
            log("缺少 GitHub token，无法检查或触发 workflow")
            return 1
        latest = latest_upstream_tv_release(token)
        if not latest:
            log("未找到上游 android-tv release")
            return 1

        state = load_state()
        if not state.get("last_upstream_tag"):
            version, code = current_edition()
            state.update({
                "last_upstream_tag": latest["tag"],
                "last_fork_version": version,
                "last_fork_version_code": code,
                "initialized_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            })
            save_state(state)
            log("初始化完成：基线上游 {}，当前 fork v{} ({})".format(latest["tag"], version, code))
            return 0

        if parse_version(latest["version"]) <= parse_version(state["last_upstream_tag"].split("-v")[-1]):
            log("上游无新 TV release（最新 {}，已处理 {}）".format(latest["tag"], state["last_upstream_tag"]))
            return 0

        log("发现上游新 TV release: {}".format(latest["tag"]))
        if not has_release_secret(token):
            log("缺少 repository secret ANDROID_RELEASE_KEYSTORE_B64，暂不准备 release；配置后下次运行自动同步")
            return 1
        ensure_repo_ready()

        tag_ref = "refs/tags/" + latest["tag"]
        tag_commit = git("rev-parse", "--verify", tag_ref + "^{commit}", check=True).stdout.strip()
        if is_ancestor(tag_commit, "main"):
            state["last_upstream_tag"] = latest["tag"]
            state["last_synced_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            save_state(state)
            log("上游 {} 的提交已包含在 fork main 中，仅更新同步基线".format(latest["tag"]))
            return 0

        already_prepared = any(
            ("from upstream " + latest["tag"]) in subject
            for subject in git("log", "-20", "--format=%s").stdout.splitlines()
        )
        if already_prepared:
            version, code = current_edition()
            log("检测到本地已准备好 v{} ({})，继续推送与触发".format(version, code))
        else:
            version, code = prepare_release(latest, state)

        git("push", "origin", "main", check=True)
        dispatch_release(token, version, code)
        state.update({
            "last_upstream_tag": latest["tag"],
            "last_fork_version": version,
            "last_fork_version_code": code,
            "last_synced_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
        save_state(state)
        log("同步完成：{} -> fork v{} ({})".format(latest["tag"], version, code))
        return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        log("同步失败: {}".format(error))
        sys.exit(1)
