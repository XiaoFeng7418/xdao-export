"""下载 GitHub Actions 的运行日志（失败时辅助排查 CI）。

日志接口重定向到带签名的临时地址。下载失败时重新请求完整日志，收到 ZIP 文件后解压。

用法：
    python tools/ci_logs.py                # 最新一次运行，打印失败步骤
    python tools/ci_logs.py --run 12345    # 指定运行 id
    python tools/ci_logs.py --job ubuntu   # 只看名字含 ubuntu 的 job
    python tools/ci_logs.py --save out.txt # 顺便存一份完整日志
    python tools/ci_logs.py --grep 超时 --context 3

查询完成后返回 0，即使所选任务失败或仍在运行。
没有任务、--job 无匹配、--save 无日志可写或 --grep 未命中时返回 1。
--job 无匹配时会列出可选任务名，并跳过文件写入。

失败、取消、超时、需要操作、启动失败和已失效的任务标记为 ✗，尚无结论的任务标记为 …。
默认下载标记为 ✗ 或 … 的任务日志。指定 --save 或 --grep 时下载所有选中任务的日志。
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

# 直接运行脚本时将仓库根目录和工具目录加入模块搜索路径，便于导入 xdao。
_TOOLS = Path(__file__).resolve().parent
_ROOT = _TOOLS.parent
for _entry in (_ROOT, _TOOLS):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from xdao.appinfo import GITHUB_REPO  # noqa: E402  （必须在上面那段 sys.path 之后）
from xdao.github_api import (  # noqa: E402
    API_BASE,
    gh_token as _gh_token,
    request_bytes,
    should_retry_ci,
)

REPO = GITHUB_REPO
API = API_BASE

# 取消、超时和启动失败等结果也使用失败标记。
FAILED_CONCLUSIONS = frozenset(
    {"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"}
)

# 限流和临时服务错误对应的 HTTP 状态码。
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})


def has_failed(conclusion: str | None) -> bool:
    """判断任务或步骤是否应标为失败。"""
    return conclusion in FAILED_CONCLUSIONS


def conclusion_text(conclusion: str | None) -> str:
    """任务尚无结论时显示运行中状态。"""
    return "还在跑" if conclusion is None else conclusion


def token() -> str:
    """按 GH_TOKEN、GITHUB_TOKEN 的顺序检查环境变量，再尝试 gh。读取失败时以 SystemExit 报告原因。"""
    try:
        return _gh_token(env_names=("GH_TOKEN", "GITHUB_TOKEN"))
    except Exception as exc:  # pragma: no cover - 仅本地辅助脚本
        raise SystemExit(f"拿不到 GitHub 令牌：{exc}") from exc


def api(path: str, tok: str, *, retries: int = 4):
    """获取 GitHub API 的 JSON 响应。

    retries 包含首次请求。第 n 次失败后等待 2n 秒再重试，末次网络异常后也会等待。
    HTTP 错误按 should_retry_ci 判断是否重试，501 和 505 不重试。
    """
    raw = request_bytes(
        "GET",
        path,
        token=tok,
        timeout=120.0,
        user_agent="xdao-ci-logs",
        attempts=retries,
        should_retry=should_retry_ci,
        backoff=lambda tries: 2.0 * tries,
        sleep_on_last_failure=True,
        on_retry=_report_retry,
        error=SystemExit,
        http_failure=lambda code, detail: f"GitHub API {code}: {detail}",
        gave_up=lambda last: f"请求失败：{path if path.startswith('http') else API + path} -> {last}",
        chain_gave_up=True,
    )
    return json.loads(raw.decode("utf-8"))


def _report_retry(tries: int, wait: float, failure: BaseException, last: BaseException) -> None:
    """仅在 HTTP 错误重试前向标准错误输出提示。超时和连接重置时静默重试。"""
    if isinstance(failure, urllib.error.HTTPError):
        print(
            f"    （GitHub API {failure.code}，第 {tries} 次：等一会儿再试）",
            file=sys.stderr,
        )


def latest_run(tok: str, repo: str = REPO) -> dict:
    runs = api(f"/repos/{repo}/actions/runs?per_page=1", tok)
    items = runs.get("workflow_runs") or []
    if not items:
        raise SystemExit("该仓库还没有任何 Actions 运行")
    return items[0]


class NoAuthRedirect(urllib.request.HTTPRedirectHandler):
    """日志重定向到带签名的临时地址时移除 Authorization，避免签名冲突。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new.headers.pop("Authorization", None)
        return new


def job_logs(tok: str, job_id: int, *, repo: str = REPO, retries: int = 5) -> str:
    """下载单个任务的日志。收到 ZIP 文件时按归档顺序合并各条目的文本。"""
    last: Exception | None = None
    for attempt in range(retries):
        try:
            opener = urllib.request.build_opener(NoAuthRedirect)
            req = urllib.request.Request(f"{API}/repos/{repo}/actions/jobs/{job_id}/logs")
            req.add_header("Accept", "application/vnd.github+json")
            req.add_header("User-Agent", "xdao-ci-logs")
            req.add_header("Authorization", f"Bearer {tok}")
            with opener.open(req, timeout=180) as resp:
                data = resp.read()
            if data[:2] == b"PK":
                with zipfile.ZipFile(io.BytesIO(data)) as zf:
                    return "\n".join(
                        zf.read(n).decode("utf-8", "replace") for n in zf.namelist()
                    )
            return data.decode("utf-8", "replace")
        except Exception as exc:
            last = exc
            print(
                f"    （下载被中断，第 {attempt + 1} 次：{type(exc).__name__}: {exc}）",
                file=sys.stderr,
            )
            time.sleep(3 * (attempt + 1))
    raise SystemExit(f"日志下载失败：{last}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="下载 xdao-export 的 CI 运行日志")
    parser.add_argument("--repo", default=REPO)
    parser.add_argument("--run", type=int, default=None, help="运行 id，默认最新一次")
    parser.add_argument("--job", default=None, help="job 名筛选，子串匹配（如 ubuntu）")
    parser.add_argument("--save", default=None, help="把完整日志写到这个文件")
    parser.add_argument("--grep", default=None, help="只打印含该子串的行")
    parser.add_argument("--context", type=int, default=0, help="配合 --grep：额外打印前后行数")
    args = parser.parse_args(argv)
    repo = args.repo
    tok = token()

    run = (
        api(f"/repos/{repo}/actions/runs/{args.run}", tok)
        if args.run
        else latest_run(tok, repo)
    )
    if run.get("status") != "completed":
        print(
            f'× 这次运行还没跑完（{run.get("status")}）'
            "—— 下面的结论不是最终结果，等它结束了再看。"
        )
    print(
        f'运行 #{run["run_number"]}  {run["name"]}  {run["head_sha"][:8]}  '
        f'{run["status"]}/{conclusion_text(run.get("conclusion"))}'
    )
    print(f'说明：{(run.get("head_commit") or {}).get("message", "").splitlines()[0] if run.get("head_commit") else ""}')

    all_jobs = api(f'/repos/{repo}/actions/runs/{run["id"]}/jobs', tok)["jobs"]
    jobs = [j for j in all_jobs if args.job.lower() in j["name"].lower()] if args.job else list(all_jobs)
    if not jobs:
        if args.job:
            print(f'× 没有名字含 "{args.job}" 的 job —— 这次运行里的 job 是：')
            for job in all_jobs:
                print(f'    {job["name"]}')
            print("  一个都没看，别当成都绿了。")
        else:
            print("× 这次运行一个 job 都没有 —— 没什么可看的。")
        if args.save:
            print(f"  也没有写 {args.save}（没有日志可写）。")
        return 1

    chunks: list[str] = []  # 保存时用任务名分隔各段日志。
    bodies: list[str] = []  # 只搜索日志正文，避免匹配到额外添加的任务名。
    for job in jobs:
        conclusion = job.get("conclusion")
        if has_failed(conclusion):
            flag = "✗"
        elif conclusion is None:
            flag = "…"
        else:
            flag = "✓"
        print(f'\n=== {flag} {job["name"]} —— {job["status"]}/{conclusion_text(conclusion)} ===')
        for step in job.get("steps", []):
            if step.get("conclusion") == "success":
                mark = "OK  "
            elif has_failed(step.get("conclusion")):
                mark = "✗ 失败"
            else:
                mark = step.get("conclusion") or "还在跑"
            print(f'  [{mark}] {step["name"]}')
        if has_failed(conclusion) or conclusion is None or args.save or args.grep:
            print("  --- 日志 ---")
            text = job_logs(tok, job["id"], repo=repo)
            chunks.append(f"########## {job['name']} ##########\n{text}")
            bodies.append(text)

    if args.save:
        if chunks:
            with open(args.save, "w", encoding="utf-8") as fh:
                fh.write("\n".join(chunks))
            print(f"\n完整日志已写入 {args.save}")
        else:
            print(f"\n× 没拉到任何日志，{args.save} 没写。")
            return 1

    if args.grep:
        import re

        pattern = re.compile(args.grep)
        hits = 0
        lines_seen = 0
        for text in bodies:
            lines = text.splitlines()
            lines_seen += len(lines)
            for i, line in enumerate(lines):
                if pattern.search(line):
                    hits += 1
                    lo = max(0, i - args.context)
                    hi = min(len(lines), i + args.context + 1)
                    print("\n".join(lines[lo:hi]))
                    print("-" * 60)
        if hits == 0:
            print(
                f'× 没有一行匹配 "{args.grep}"：在 {len(bodies)} 个 job、{lines_seen} 行日志里找过，'
                "是真没有 —— 这不是「CI 没问题」。"
            )
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
