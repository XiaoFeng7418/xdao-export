"""通过 GitHub Git Data API 创建提交，适用于需要 API 传输的场景。

GitHub 根据 API 字段重新生成远端 Git 对象。日期在读取时统一转换为 UTC，因此远端对象
可能无法根据 API 返回值复算为与本地完全相同的 SHA。提交消息必须从原始 commit 对象读取，
以保留末尾换行；``git log --pretty=%B`` 会补入换行，不能用于此处。

用法：
    python tools/push_via_api.py --repo XiaoFeng7418/xdao-export --branch master
    python tools/push_via_api.py --repo ... --branch main --dry-run

``--dry-run`` 不创建提交或更新分支引用，但会在远端创建未引用的 blob/tree 对象；
GitHub 会在之后回收这些对象，因此该选项仍会产生远端写入。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 直接运行脚本时，需将仓库根目录加入模块搜索路径才能导入 xdao.github_api。
if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from xdao.github_api import (  # noqa: E402  （必须在上面那段 sys.path 之后）
    API_BASE,
    ApiError,
    gh_token as _gh_token,
    git as _git,
    linear_backoff,
    request_bytes,
)

API = API_BASE


def gh_token() -> str:
    """取 GitHub 令牌：优先环境变量，其次 PATH 上的 gh（可用 XDAO_GH 指定路径）。

    实现搬去了 :mod:`xdao.github_api`（四个脚本共用一份），这里保留原来的名字 ——
    调用方与测试认的都是 ``push_via_api.gh_token``。本脚本原先那两句话与别处不同
    （``XDAO_GH`` 后面不带「指向 gh.exe」、失败时把 gh 的 stderr 带出来），照旧传回去。
    """
    return _gh_token(
        missing="找不到 gh（{gh}）；请先 gh auth login，或设置 XDAO_GH",
        failed="取不到 gh 令牌：{stderr}",
    )


def api(token: str, method: str, path: str, payload: dict | None = None,
        retries: int = 4) -> dict:
    """调用 GitHub API。请求失败时按策略重试，以处理暂时性网络异常。

    重试与退避的实现在 :func:`xdao.github_api.request_bytes`；这里保留原先的行为：
    ``retries`` 仍是**重试次数**（总尝试 ``retries + 1`` 次）、等待曲线 ``min(20, 2×第几次)``、
    ``xdao-push`` 的 User-Agent 与 ``X-GitHub-Api-Version`` 头、提示文案一字不改，
    最后那次失败仍带 ``from last_error`` 的因果链，4xx（除 429）仍立刻抛、不退避。
    """
    body = request_bytes(
        method,
        path,
        token=token,
        payload=payload,
        timeout=180.0,
        user_agent="xdao-push",
        api_version="2022-11-28",
        attempts=retries + 1,
        backoff=lambda tries: linear_backoff(tries, limit=20.0),
        on_retry=lambda tries, wait, failure, last: print(
            f"    （网络失败，{wait:.0f} 秒后重试 {tries + 1}/{retries + 1}："
            f"{type(last).__name__}）"
        ),
        retry_error=lambda exc, detail: ApiError(f"{method} {path} -> {exc.code} {detail}"),
        gave_up=lambda last: f"{method} {path} 连续 {retries + 1} 次失败：{last}",
        chain_gave_up=True,
    )
    return json.loads(body) if body else {}


#: 保留 push_via_api.git 供现有调用方和测试使用。
git = _git


def commit_message(sha: str) -> str:
    """原样取出一条提交的说明（逐字节，含或不含结尾换行都保持原样）。

    不能用 `git log --pretty=%B`：它会给没有结尾换行的说明擅自补一个 `\n`，
    于是拼出来的对象多一个字节、sha 与本地对不上（本地历史里确实两种都有）。
    """
    raw = git("cat-file", "commit", sha)
    _, _, body = raw.partition(b"\n\n")
    return body.decode("utf-8")


def local_commits() -> list[dict]:
    """按从旧到新的顺序读取本地全部提交及其树结构。"""
    shas = git("rev-list", "--reverse", "HEAD").decode().split()
    commits = []
    for sha in shas:
        meta = git(
            "show", "-s",
            "--format=%T%n%P%n%an%n%ae%n%aI%n%cn%n%ce%n%cI",
            sha,
        ).decode("utf-8").split("\n")
        # 单独读取提交说明，避免 git show 的格式化输出改变末尾换行。
        message = commit_message(sha)
        tree_shas = git("ls-tree", "-r", "-z", sha)
        entries = []
        for raw in tree_shas.split(b"\0"):
            if not raw:
                continue
            head, _, name = raw.partition(b"\t")
            mode, otype, osha = head.decode().split()
            entries.append(
                {"mode": mode, "type": otype, "sha": osha, "path": name.decode("utf-8")}
            )
        commits.append(
            {
                "sha": sha,
                "tree": meta[0],
                "parents": meta[1].split() if meta[1].strip() else [],
                "author_name": meta[2],
                "author_email": meta[3],
                "author_date": meta[4],
                "committer_name": meta[5],
                "committer_email": meta[6],
                "committer_date": meta[7],
                # Git Data API 使用 ISO 日期，重建提交对象时使用 Git 原始格式 {epoch} {±HHMM}。
                "author_date_git": git_date(meta[4]),
                "committer_date_git": git_date(meta[7]),
                "message": message,
                "entries": entries,
            }
        )
    return commits


def remote_chain(repo: str, token: str, head: str, limit: int = 100) -> list[dict]:
    """取远端分支上最近的若干提交（从旧到新），用于判断哪些已经推过。"""
    if not head:
        return []
    chain = []
    sha = head
    while sha and len(chain) < limit:
        data = api(token, "GET", f"/repos/{repo}/git/commits/{sha}")
        chain.append(data)
        parents = data.get("parents") or []
        sha = parents[0]["sha"] if parents else ""
    chain.reverse()
    return chain


def _same_email(a: str, b: str) -> bool:
    return (a or "").strip().lower() == (b or "").strip().lower()


def _same_instant(a: str, b: str) -> bool:
    """比较两个时间是否为同一时刻（容忍时区写法不同，例如 +08:00 与 Z）。"""
    from datetime import datetime

    if not a or not b:
        return False
    try:
        left = datetime.fromisoformat(a.replace("Z", "+00:00"))
        right = datetime.fromisoformat(b.replace("Z", "+00:00"))
    except ValueError:
        return a == b
    if left.tzinfo is None:
        left = left.replace(tzinfo=timezone.utc)
    if right.tzinfo is None:
        right = right.replace(tzinfo=timezone.utc)
    return left == right


def git_ident(date_text: str, name: str, email: str) -> str:
    """把任意写法的时间转成 git 提交对象里的 `{epoch} {±HHMM}` 写法。

    实测（2026-09-30）：GitHub 的提交对象**会保留**项目送上去的偏移量，
    例如送 `2026-09-05T22:44:23+08:00` 存下来就是 `1788619463 +0800`；
    但 **接口读回来的 date 一律被改写成 `...Z`**。所以偏移量从接口那边
    是拿不回来的 —— 这也正是「树一样、sha 不一样」无法从接口侧弥合的根因。
    """
    return f"{name} <{email}> {git_date(date_text)}"


def git_date(date_text: str) -> str:
    """把带时区的时间写成 git 提交对象里的 `{epoch} {±HHMM}`。"""
    moment = datetime.fromisoformat(date_text.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    total = int((moment.utcoffset() or timedelta(0)).total_seconds())
    sign = "-" if total < 0 else "+"
    total = abs(total)
    return f"{int(moment.timestamp())} {sign}{total // 3600:02d}{(total % 3600) // 60:02d}"


def _api_date_to_git(value: str) -> str:
    """把 GitHub 返回的 ISO 时间转成 git 提交对象里的写法。"""
    from datetime import datetime

    if not value:
        return ""
    text = value.replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return value
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    offset = moment.utcoffset() or timedelta(0)
    total = int(offset.total_seconds())
    sign = "-" if total < 0 else "+"
    total = abs(total)
    return f"{int(moment.timestamp())} {sign}{total // 3600:02d}{(total % 3600) // 60:02d}"


def git_commit_object(commit: dict, *, tree: str, parents: list[str], message: str) -> bytes:
    """按 git 的规范拼出提交对象的原始字节（用于自己算 sha）。

    时间必须用 `{epoch} {±HHMM}` 写法；commit 字典里的 `author_date` 是 ISO 写法
    （那是喂给 API 的），所以优先用 `author_date_git`。
    """
    author_date = commit.get("author_date_git") or git_date(commit["author_date"])
    committer_date = commit.get("committer_date_git") or git_date(commit["committer_date"])
    lines = [f"tree {tree}"]
    lines += [f"parent {p}" for p in parents]
    lines.append(f"author {commit['author_name']} <{commit['author_email']}> {author_date}")
    lines.append(
        f"committer {commit['committer_name']} <{commit['committer_email']}> {committer_date}"
    )
    # 头部后留一个空行，再原样追加 git cat-file commit 读取的提交说明。
    # git log --pretty=%B 可能补上末尾换行，导致提交对象 ID 改变。
    return ("\n".join(lines) + "\n\n" + message).encode("utf-8")


def commit_object_probe(commit: dict, *, tree: str, parents: list[str]) -> str:
    """返回一段人类可读的说明：这条提交的对象字节如何复算出来。

    用于在没有 `git cat-file` 原文字节时（例如校验远端对象）判断差异出在哪。
    """
    body = commit["message"]
    candidates = {
        "原样": body,
        "去掉尾换行": body.rstrip("\n"),
        "补一个尾换行": body if body.endswith("\n") else body + "\n",
    }
    tried = []
    for label, text in candidates.items():
        raw = git_commit_object(commit, tree=tree, parents=parents, message=text)
        tried.append(f"{label}={_sha_of(raw)[:8]}")
    return "候选复算：" + "，".join(tried)


def _sha_of(raw: bytes) -> str:
    import hashlib

    return hashlib.sha1(b"commit " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


def diagnose_commit_mismatch(commit: dict, tree: str, remote: dict, created: str) -> str:
    """弄清"树一样但 sha 不一样"实际差在哪。

    两种情况要分开说，不然就是在猜：
      ① 本地这份能用「本地字段 + 本地父链」复算出本地 sha → 本地对象没毛病，
         那差异必然出在远端那份字节上；
      ② 远端那份的字节**无法**从接口返回值复算出来 → 因为接口把日期改写成 UTC
         （`...Z`），偏移量（例如 `+0800`）拿不回来，而偏移量是提交对象的一部分。
         这种情况只能靠 `git push` 把本地对象原样送上去，接口通道弥合不了。
    """
    parents = [p["sha"] for p in (remote.get("parents") or [])]
    remote_message = remote.get("message") or ""

    def sha_for(message: str, use_remote_meta: bool) -> str:
        payload = commit
        if use_remote_meta:
            payload = dict(commit)
            payload["author_name"] = (remote.get("author") or {}).get("name", commit["author_name"])
            payload["author_email"] = (remote.get("author") or {}).get("email", commit["author_email"])
            payload["author_date_git"] = _api_date_to_git((remote.get("author") or {}).get("date", ""))
            payload["committer_name"] = (remote.get("committer") or {}).get("name", commit["committer_name"])
            payload["committer_email"] = (remote.get("committer") or {}).get("email", commit["committer_email"])
            payload["committer_date_git"] = _api_date_to_git(
                (remote.get("committer") or {}).get("date", "")
            )
        return _sha_of(git_commit_object(payload, tree=tree, parents=parents, message=message))

    local_ok = sha_for(commit["message"], use_remote_meta=False) == commit["sha"]
    if not local_ok:
        return (
            "本地提交对象就无法复算（连本地 sha 都对不上）——"
            "本地历史可能被重写过，请检查 `git log` 与工作区状态"
        )
    if sha_for(remote_message, use_remote_meta=True) == created:
        delta = "提交说明" if remote_message != commit["message"] else "作者/提交时间/父提交"
        return f"远端对象可复算，差异在：{delta}"
    return (
        "远端对象无法用接口返回值复算：接口返回的日期被改写成 UTC（`...Z`），"
        "原始时区偏移丢失，而偏移量是提交对象的一部分。"
        "接口通道因此无法让两边 sha 对齐，需要用 `git push` 把本地对象原样送上去"
        "；网络受限时需按环境配置代理。"
    )


def _same_commit(local_commit: dict, remote_commit: dict) -> bool:
    remote_author = remote_commit.get("author") or {}
    return (
        local_commit["message"].strip() == (remote_commit.get("message") or "").strip()
        and _same_email(local_commit["author_email"], remote_author.get("email", ""))
        and _same_instant(local_commit["author_date"], remote_author.get("date", ""))
    )


def pushed_count_from_git(head: str, total: int) -> int | None:
    """用本地 git 图算「远端推上去了几条」；本地没有远端那个对象时返回 None。

    这是最快也最准的一条路：`git rev-list --count <head>..HEAD` 直接在本地算，
    零网络请求（实测 2.2 秒/次的接口调用省掉）。只有本地缺远端对象（比如刚在网页上
    改过历史、或换了机器）时才回落到 API 那条路。
    """
    if not head or total <= 0:
        return None
    try:
        git("merge-base", "--is-ancestor", head, "HEAD")
    except ApiError:
        return None  # 本地缺少该对象或无法确认它是 HEAD 的祖先。
    try:
        pending = int(git("rev-list", "--count", f"{head}..HEAD").decode().strip() or "0")
    except (ApiError, ValueError, UnicodeDecodeError):
        return None
    if pending < 0 or pending > total:
        return None
    return total - pending


#: 每个远端提交需单独请求。校验深度包含分支顶端，限制沿第一父提交链回溯的请求数。
VERIFY_DEPTH = 4


def pushed_count_from_head(
    repo: str, token: str, head: str, local: list[dict], limit: int = 0
) -> int:
    """远端顶端对应本地第几个提交：返回「本地已经推上去的提交个数」。

    此处不使用 `find_pushed_prefix(local, remote_chain(...))`：`remote_chain`
    只取最近 100 条，而本地历史早就超过 100 条了，于是「本地第 1 个提交」永远不在
    窗口里，匹配数恒为 0 —— 每次推送都会重建全部提交、重传一千多个 blob
    （2026-10-25 实测：一次传了 1360 个 blob，耗掉一个多小时）。

    做法：先在**本地**找到与远端顶端对应的那条（本地末尾可能还有没推的新提交），
    再抽检最近 `VERIFY_DEPTH` 条父链确认没有被改写；对不上就只认对上那段。
    开销 = 1 次请求定位 + 最多 VERIFY_DEPTH 次抽检，与历史长短无关
    （逐条全量校验两百多条要 485 秒，实测）。

    `limit` > 0 时最多往回数这么多条（防御远端链意外很长的情况）。
    """
    if not local or not head:
        return 0
    limit = limit if limit > 0 else len(local)
    # 远端与本地 HEAD 相同时无需再请求提交详情。
    if head == local[-1].get("sha"):
        return min(len(local), limit)
    try:
        top = api(token, "GET", f"/repos/{repo}/git/commits/{head}")
    except ApiError:
        return 0
    if not isinstance(top, dict):
        return 0
    start = -1
    for offset in range(len(local)):
        index = len(local) - 1 - offset
        if _same_commit(local[index], top):
            start = index
            break
    if start < 0:
        return 0
    pushed = start + 1
    if limit < pushed:
        pushed = limit
    # 沿第一父提交链比对，遇到差异时只计入已匹配的提交。
    matched = 1
    sha = ((top.get("parents") or [{}])[0] or {}).get("sha") or ""
    position = start - 1
    while sha and position >= 0 and matched < min(VERIFY_DEPTH, pushed):
        try:
            remote = api(token, "GET", f"/repos/{repo}/git/commits/{sha}")
        except ApiError:
            break
        if not isinstance(remote, dict) or not _same_commit(local[position], remote):
            return matched
        matched += 1
        sha = ((remote.get("parents") or [{}])[0] or {}).get("sha") or ""
        position -= 1
    return pushed


def find_pushed_prefix(local: list[dict], remote: list[dict]) -> int:
    """返回「本地提交中已经推到远端」的个数。

    以提交说明 + 作者邮箱 + 作者时间比对：即使因为排除大文件、重写提交等原因
    导致 tree 与 sha 不同，也能认出同一条改动，从而只推送新增的部分。

    对齐方式：在远端链里找**能连续匹配最多个本地提交**的起点。
    远端链常比本地长（重跑推送、修正提交都会留下同名的旧副本），
    因此不能只认某一次匹配 —— 取最长匹配才不会漏判或误报。
    """
    if not local or not remote:
        return 0
    best = 0
    for start in range(len(remote)):
        if not _same_commit(local[0], remote[start]):
            continue
        matched = 0
        for offset, local_commit in enumerate(local):
            position = start + offset
            if position >= len(remote) or not _same_commit(local_commit, remote[position]):
                break
            matched += 1
        best = max(best, matched)
    return best


def blob_content(sha: str) -> bytes:
    return git("cat-file", "blob", sha)


def build_path_tree(entries: list[dict], repo: str, token: str, cache: dict) -> str:
    """按路径逐层构建树，返回根树 sha。

    结构与文件分开存放：同名的情况下（例如既有 foo 文件又有 foo/ 目录）
    也不会互相覆盖，同时避免把文件条目误当成子树。
    """
    root: dict = {"files": {}, "dirs": {}}
    for entry in entries:
        parts = entry["path"].split("/")
        node = root
        for part in parts[:-1]:
            node = node["dirs"].setdefault(part, {"files": {}, "dirs": {}})
        node["files"][parts[-1]] = entry

    def create_tree(node: dict) -> str:
        items = []
        for name, entry in node["files"].items():
            items.append(
                {
                    "path": name,
                    "mode": entry["mode"],
                    "type": "blob",
                    "sha": entry["sha"],
                }
            )
        for name, child in node["dirs"].items():
            items.append(
                {
                    "path": name,
                    "mode": "040000",
                    "type": "tree",
                    "sha": create_tree(child),
                }
            )
        # Git 的树排序规则将目录名视为以 `/` 结尾。
        items.sort(key=lambda item: item["path"] + ("/" if item["type"] == "tree" else ""))
        result = api(token, "POST", f"/repos/{repo}/git/trees", {"tree": items})
        cache.setdefault("trees", set()).add(result["sha"])
        return result["sha"]

    return create_tree(root)


def upload_blobs(
    commits: list[dict], repo: str, token: str, known: set[str], exclude: set[str]
) -> int:
    """上传本地有、远端还没有的 blob（按 sha 去重）。返回上传个数。"""
    unique: dict[str, dict] = {}
    for commit in commits:
        for entry in commit["entries"]:
            if entry["path"] in exclude:
                continue
            unique.setdefault(entry["sha"], entry)
    uploaded = 0
    total = len(unique)
    for index, (sha, entry) in enumerate(unique.items(), start=1):
        if sha in known:
            continue
        content = blob_content(sha)
        payload = {
            "content": base64.b64encode(content).decode("ascii"),
            "encoding": "base64",
        }
        result = api(token, "POST", f"/repos/{repo}/git/blobs", payload)
        if result.get("sha") != sha:
            raise ApiError(f"blob sha 不一致：本地 {sha} / 远端 {result.get('sha')}")
        known.add(sha)
        uploaded += 1
        print(f"    [{index}/{total}] {sha[:8]} {entry['path']} ({len(content)} 字节)")
    return uploaded


def unknown_excludes(commits: list[dict], exclude: set[str]) -> list[str]:
    """挑出 `--exclude` 里在本地历史中一个都没出现的路径（多半是写错了）。

    写错一个字母的代价是把本该留在本地的大文件传上去，所以调用方要在任何网络写入
    之前就停下（先验再动）。这里对着**全部**本地提交找，而不是只对着这次要推的那些：
    某个路径只出现在很早的提交里、这次推送里没有，是正常情况，不该报警。
    """
    seen = {entry["path"] for commit in commits for entry in commit["entries"]}
    return sorted(path for path in exclude if path not in seen)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="用 GitHub API 推送本地提交")
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--branch", required=True, help="远端分支名")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只校验：不创建提交、不动分支引用（为核对树，仍会在远端留下未引用的 blob/tree 对象）",
    )
    parser.add_argument("--expect-head", default="", help="远端当前分支 sha，不符则中止")
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="不推送到远端的路径（可重复）；用于把体积很大的构建产物留在本地",
    )
    args = parser.parse_args(argv)
    exclude = set(args.exclude)

    repo_root = Path(__file__).resolve().parent.parent

    os.chdir(repo_root)

    token = gh_token()
    commits = local_commits()
    print(f"本地共 {len(commits)} 个提交，目标 {args.repo}@{args.branch}")

    # 上传前检查排除路径，避免拼写错误导致意外上传大文件。
    unknown = unknown_excludes(commits, exclude)
    if unknown:
        print("× --exclude 里的这些路径在本地历史里根本不存在：" + "、".join(unknown))
        print("  写错一个字母，本该留在本地的大文件就会被传上去 —— 先核对路径再重来。")
        return 1

    known_blobs: set[str] = set()
    try:
        head = api(token, "GET", f"/repos/{args.repo}/git/ref/heads/{args.branch}")
        remote_head = head["object"]["sha"]
        print(f"远端 {args.branch} 当前指向 {remote_head[:8]}")
        if args.expect_head and remote_head != args.expect_head:
            raise ApiError(f"远端分支 sha 与预期不符：{remote_head} != {args.expect_head}")
    except ApiError as exc:
        if "404" in str(exc):
            remote_head = ""
            print(f"远端还没有 {args.branch} 分支，将新建")
        else:
            raise

    # 复用远端分支当前树中的 blob，避免重复上传大文件。
    if remote_head:
        try:
            remote_tree = api(token, "GET", f"/repos/{args.repo}/git/trees/{remote_head}?recursive=1")
            for item in remote_tree.get("tree", []):
                if item.get("type") == "blob":
                    known_blobs.add(item["sha"])
            print(f"远端已有 {len(known_blobs)} 个 blob 可复用")
        except ApiError as exc:
            print(f"（读取远端树失败，将重新上传全部 blob：{exc}）")

    # 以远端分支当前指向的提交为父提交。
    parent = remote_head or None
    pending = commits
    if remote_head:
        try:
            if commits and remote_head == commits[-1]["sha"]:
                print("远端分支的顶端就是本地 HEAD，没有需要推送的新提交。")
                return 0
            # 优先在本地判断祖先关系，无法确定时再通过 API 从远端分支顶端回溯。
            # 远端历史窗口可能不包含本地最早的提交，按前缀匹配会误判为尚未推送。
            pushed = pushed_count_from_git(remote_head, len(commits))
            if pushed is None:
                pushed = pushed_count_from_head(args.repo, token, remote_head, commits)
            if pushed:
                print(f"远端已有 {pushed} 个提交与本地对应，从第 {pushed + 1} 个开始推送")
                pending = commits[: len(commits) - pushed]
            if not pending:
                print("没有需要推送的新提交，远端已是最新。")
                return 0
        except ApiError as exc:
            print(f"（读取远端历史失败，将按完整历史重建：{exc}）")
            parent = None

    print("1) 上传缺失的 blob")
    if exclude:
        print(f"   按约定排除：{'、'.join(sorted(exclude))}")
    uploaded = upload_blobs(pending, args.repo, token, known_blobs, exclude)
    print(f"   本次上传 {uploaded} 个 blob")

    print("2) 构建树与提交")
    cache: dict = {}
    new_shas = []
    sha_mismatch = False
    for commit in pending:
        entries = [e for e in commit["entries"] if e["path"] not in exclude]
        tree_sha = build_path_tree(entries, args.repo, token, cache)
        if tree_sha != commit["tree"] and not exclude:
            raise ApiError(f"树 sha 不一致：本地 {commit['tree']} / 重建 {tree_sha}")
        payload = {
            "message": commit["message"],
            "tree": tree_sha,
            "author": {
                "name": commit["author_name"],
                "email": commit["author_email"],
                "date": commit["author_date"],
            },
            "committer": {
                "name": commit["committer_name"],
                "email": commit["committer_email"],
                "date": commit["committer_date"],
            },
        }
        if parent:
            payload["parents"] = [parent]
        if args.dry_run:
            print(f"    [演练] 将创建提交（父 {parent[:8] if parent else '无'}）：{commit['message'].splitlines()[0][:50]}")
            parent = "DRYRUN"
            continue
        result = api(token, "POST", f"/repos/{args.repo}/git/commits", payload)
        created = result["sha"]
        if created == commit["sha"]:
            print(f"    提交 {created[:8]} 与本地一致 ✓  {commit['message'].splitlines()[0][:46]}")
        elif tree_sha != commit["tree"]:
            # 排除路径会改变树的内容，提交对象 ID 也随之改变。
            print(
                f"    提交 {created[:8]}（本地 {commit['sha'][:8]}，"
                f"内容因排除项与本地不同）  {commit['message'].splitlines()[0][:40]}"
            )
        else:
            # 树相同但提交对象 ID 不同，需逐项核对提交信息，包括说明末尾的换行。
            reason = diagnose_commit_mismatch(commit, tree_sha, result, created)
            print(
                f"    提交 {created[:8]}（本地 {commit['sha'][:8]}，{reason}）"
                f"  {commit['message'].splitlines()[0][:40]}"
            )
            sha_mismatch = True
        new_shas.append(created)
        parent = created

    if args.dry_run:
        print(
            "演练结束：没有创建提交，也没有动分支引用"
            "（上面为核对树而建的 blob/tree 对象是未引用的，GitHub 会自行回收）。"
        )
        return 0

    print("3) 更新分支引用")
    final = new_shas[-1]
    if remote_head:
        api(token, "PATCH", f"/repos/{args.repo}/git/refs/heads/{args.branch}",
            {"sha": final, "force": True})
    else:
        api(token, "POST", f"/repos/{args.repo}/git/refs",
            {"ref": f"refs/heads/{args.branch}", "sha": final})
    # 回读远端分支引用，确认它仍指向目标提交后再报告成功。
    check = api(token, "GET", f"/repos/{args.repo}/git/ref/heads/{args.branch}")
    actual = ""
    if isinstance(check, dict):
        obj = check.get("object")
        if isinstance(obj, dict):
            actual = str(obj.get("sha") or "")
    if actual != final:
        print(
            f"错误：{args.branch} 回读指向 {actual[:8] or '（没拿到）'}，"
            f"不是刚推的 {final[:8]}。提交对象可能已经上传，但分支没动。",
            file=sys.stderr,
        )
        return 1
    print(f"   {args.branch} -> {actual[:8]}（已回读确认）")
    if sha_mismatch:
        print(
            "警告：有提交的 sha 与本地不一致（原因见上）。这会让本地与远端的提交"
            "\n      看起来像两条历史，`repo_check.py` 的「本地提交都已推送」也会误报。"
            "\n      确认远端文件与本地一致后，可用 `git push --force-with-lease` 让两边 sha 对齐。"
        )
    else:
        print("完成，远端提交与本地逐一对应（sha 完全相同）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
