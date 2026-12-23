"""浏览器登录流程与兼容接口。

用户在独立资料目录的 Edge 或 Chrome 窗口中登录。CDP 通信由
:mod:`xdao.cdp` 处理，与 PDF 渲染共用标准库实现。窗口和进程的生命周期
由 :mod:`xdao.browser` 管理。
"""

from __future__ import annotations

import errno as errno
import json
import os
import re
import shutil as shutil
import subprocess as subprocess
import tempfile
import threading as threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping as Mapping

from .browser.defaults import (
    LOGIN_URL as LOGIN_URL,
    STARTING_GRACE as STARTING_GRACE,
    STARTING_POLL as STARTING_POLL,
    STARTING_WAIT as STARTING_WAIT,
    USER_DATA_DIR_NAME as USER_DATA_DIR_NAME,
)
from .browser.discovery import (
    _CANDIDATES as _CANDIDATES,
    _DEFAULT_BROWSER_KEY as _DEFAULT_BROWSER_KEY,
    _EXE_NAMES as _EXE_NAMES,
    _REGISTRY_OPENER as _REGISTRY_OPENER,
    BrowserInfo as BrowserInfo,
    _default_browser_label as _default_browser_label,
    _env_lookup as _env_lookup,
    _guess_name as _guess_name,
    _name_of_executable as _name_of_executable,
    _registry as _registry,
    _windows_default_exe as _windows_default_exe,
    browser_candidates as browser_candidates,
    find_browser as find_browser,
    known_paths as known_paths,
    ordered_browsers as ordered_browsers,
)
from .browser.launch import (
    _dead_on_startup as _dead_on_startup,
    _devtools_read_failure as _devtools_read_failure,
    _parse_devtools_file as _parse_devtools_file,
    _port_file_fresh as _port_file_fresh,
    _profile_failure as _profile_failure,
    build_args as build_args,
    parse_devtools_port as parse_devtools_port,
)
from .browser.lifecycle import LoginBrowser as LoginBrowser
from .browser.processes import (
    _kill_process_tree as _kill_process_tree,
    _kill_processes_using_profile as _kill_processes_using_profile,
    _parse_profile_process_pids as _parse_profile_process_pids,
    _parse_program_profile_lines as _parse_program_profile_lines,
    _parse_user_data_dir as _parse_user_data_dir,
    profile_of_process as profile_of_process,
    profile_process_pids as profile_process_pids,
    program_profile_dirs as program_profile_dirs,
)
from .browser.profiles import (
    _FALLBACK_DIR_RE as _FALLBACK_DIR_RE,
    _FRESH_PROFILE_SEQ as _FRESH_PROFILE_SEQ,
    DEAD_PROFILE_MARKER as DEAD_PROFILE_MARKER,
    DEAD_PROFILE_STRIKES as DEAD_PROFILE_STRIKES,
    STDERR_TAIL_CHARS as STDERR_TAIL_CHARS,
    STDERR_TAIL_LINES as STDERR_TAIL_LINES,
    SWEEP_MIN_AGE as SWEEP_MIN_AGE,
    SWEEP_PROBE_TIMEOUT as SWEEP_PROBE_TIMEOUT,
    TEMP_DIR_PREFIXES as TEMP_DIR_PREFIXES,
    _clear_dead_profile_strikes as _clear_dead_profile_strikes,
    _dead_profile_strikes as _dead_profile_strikes,
    _first_line_of as _first_line_of,
    _is_fallback_profile_dir as _is_fallback_profile_dir,
    _is_our_profile_dir as _is_our_profile_dir,
    _is_temp_profile_dir as _is_temp_profile_dir,
    _note_dead_profile_strike as _note_dead_profile_strike,
    _profile_in_use as _profile_in_use,
    _quarantine_profile_dir as _quarantine_profile_dir,
    _read_stderr_tail as _read_stderr_tail,
    _stderr_log_path as _stderr_log_path,
    _sweep_one_profile_dir as _sweep_one_profile_dir,
    fallback_profile_dirs as fallback_profile_dirs,
    fresh_profile_dir as fresh_profile_dir,
    sweep_stale_fallback_profiles as sweep_stale_fallback_profiles,
    sweep_stale_temp_profiles as sweep_stale_temp_profiles,
    user_data_dir as user_data_dir,
)
from .browser.windows import (
    _is_starting_window as _is_starting_window,
    _remove_dir as _remove_dir,
    _window_candidates as _window_candidates,
    kill_profile_processes as kill_profile_processes,
    live_browser_dirs as live_browser_dirs,
    stale_window_dirs as stale_window_dirs,
    starting_window_dirs as starting_window_dirs,
    sweep_orphan_profiles as sweep_orphan_profiles,
    wait_for_attachable_window as wait_for_attachable_window,
)
from .browser_flags import launch_flags as launch_flags

#: 禁用 Edge 隐式登录，避免在独立资料目录中自动使用 Windows 账号。
_DISABLE_FEATURES = "Translate,msImplicitSignin"
# 测试替换此常量可避免修改全局 os.name，后者会影响 pathlib 和 pytest。
_IS_WINDOWS = os.name == "nt"
COOKIE_LIST_PATH = "/Member/User/Cookie/index.html"
COOKIE_SITE = "https://www.nmbxd1.com"

# 调试端口文件可能尚未写完，需短间隔轮询。
_POLL_INTERVAL = 0.2
# 先等待浏览器写盘退出，超时后才强制终止。
_STOP_GRACE = 8.0
# 浏览器退出后可能仍有文件句柄未释放，删除临时资料目录时允许短暂重试。
TEMP_PROFILE_WAIT = 3.0
#: 启动进程可能在窗口就绪前退出，预留等待调试端口的时间，避免重复开窗。
RELAUNCH_GRACE = 8.0
#: 指定 PowerShell 输出编码，避免中文资料目录在重定向时出现乱码。
_PS_UTF8 = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"


def _decode_ps_output(raw: bytes | str) -> str:
    """解码 PowerShell 输出，字符串直接返回。

    Windows PowerShell 5.1 重定向输出时可能忽略指定的 UTF-8 编码。
    发现替换字符后，按顺序尝试 GBK 和系统代码页。
    """
    if isinstance(raw, str):
        return raw
    text = raw.decode("utf-8", errors="replace")
    if "\ufffd" not in text:
        return text
    for encoding in ("gbk", "mbcs"):
        try:
            return raw.decode(encoding, errors="replace")
        except LookupError:  # pragma: no cover  非 Windows 环境可能缺少 mbcs
            continue
    return text


#: 清理临时目录前尝试结束仍占用该目录的浏览器进程。测试时可禁用此步骤。
_KILL_PROFILE_PROCESSES = _IS_WINDOWS
#: 补查进程以识别名称带进程号和时间戳的临时目录。保留现有窗口的端口文件。
_PROCESS_CENSUS = _IS_WINDOWS
# 限制每个候选窗口的只读检查时间，避免多窗口场景下启动过慢。
WINDOW_PROBE_TIMEOUT = 3.0
# 限制周期性诊断耗时，避免阻塞登录轮询。
JAR_WITNESS_TIMEOUT = 1.5
# 限制单个粘贴值的字符集，排除 HTML 和 JSON 片段。
_BARE_VALUE_RE = re.compile(r"^[A-Za-z0-9._~+/=-]+$")
# 启动和连接失败提示共用此文本。重试逻辑依赖该文本识别启动后立即退出的进程。
_DEAD_ON_STARTUP_MARKER = "刚起来就退出了"


def _site_host() -> str:
    """返回用于判断站内页面的主机名。"""
    return urllib.parse.urlsplit(COOKIE_SITE).hostname or ""


def ensure_login_page(session: "CDPSession") -> bool:
    """仅在标签页位于站外或尚为空白时导航到登录页，返回是否执行了导航。

    保留用户正在操作的站内页面。空白页缺少同源上下文，不能用于站内请求。
    """
    try:
        current = session.current_url()
    except CdpError:
        current = ""
    if urllib.parse.urlsplit(current).hostname == _site_host():
        return False
    session.call("Page.navigate", {"url": LOGIN_URL})
    return True


def browser_open(
    info: BrowserInfo,
    profile: Path,
    proxy: str = "",
    timeout: float = 20.0,
) -> LoginBrowser:
    """启动浏览器并等待就绪，返回支持上下文管理的句柄。"""
    return LoginBrowser(info, profile, proxy, timeout).start()


# 协议层兼容导出
# 界面、测试和外部脚本依赖以下名称，即使模块内没有直接引用也应保留。
from .cdp import (  # noqa: E402, F401
    _SITE_WAIT,
    OPCODE_BINARY,
    OPCODE_CLOSE,
    OPCODE_CONTINUATION,
    OPCODE_PING,
    OPCODE_PONG,
    OPCODE_TEXT,
    CdpError,
    CDPSession,
    Frame,
    _accept_key,
    _FrameReader,
    _http_json,
    _split_ws_url,
    _ws_handshake,
    build_frame,
    http_json,  # _http_json 的公开名
    read_frame,
)

# 保留原有异常名称和类型，兼容旧调用方。
BrowserLoginError = CdpError


# 由调用方指定站点前缀，使通用 CDP 模块无需依赖站点配置。
SITE_URLS = (COOKIE_SITE, LOGIN_URL)


def _new_session(
    ws_url: str, timeout: float = 15.0, failure_hint: Callable[[], str] | None = None
) -> CDPSession:
    """用站点前缀创建会话，调用时解析 CDPSession 和 _http_json，便于替换测试依赖。

    调试接口重试期间通过 failure_hint 检查进程状态，进程退出时可提前报告原因。
    """
    names = globals()
    return names["CDPSession"](
        ws_url,
        timeout=timeout,
        site_urls=list(SITE_URLS),
        http_json=names["_http_json"],
        failure_hint=failure_hint,
    )


def _pick_page(pages: list[dict]) -> dict:
    """优先选择站内标签页，其次选择非浏览器内部页面，最后使用首个标签页。"""
    from .cdp import pick_page, pick_site_page

    site = pick_site_page(pages, list(SITE_URLS))
    return site if site is not None else pick_page(pages)


def _pick_site_page(pages: list[dict]) -> dict | None:
    """返回站内标签页，找不到时返回 None。"""
    from .cdp import pick_site_page

    return pick_site_page(pages, list(SITE_URLS))


# 登录信息解析


#: 排除站点返回的错误提示等自然语言文本，包括中日韩文字和全角标点。
_LOOKS_LIKE_PROSE = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")


def looks_like_userhash(value: str) -> bool:
    """粗略检查输入格式，实际有效性需由服务端验证。

    输入可能包含非 ASCII 字符。只排除长度不足、空白、分隔符和明显的页面文本。
    """
    if not value or len(value) < 6:
        return False
    if ";" in value or "<" in value or ">" in value:
        return False
    # 空格也属于可打印字符，需单独排除。
    if any(character.isspace() for character in value):
        return False
    if _LOOKS_LIKE_PROSE.search(value):
        return False
    return any(character.isprintable() for character in value)


def _bare_candidate(token: str) -> str | None:
    """去除成对引号后检查单个值。含等号的片段交给明确带前缀的分支处理。"""
    candidate = token.strip().strip("\"'").strip()
    if "=" in candidate:
        return None
    if not _BARE_VALUE_RE.match(candidate):
        return None
    return candidate if looks_like_userhash(candidate) else None


def parse_userhash_input(text: str) -> str | None:
    """解析用户粘贴的内容，先识别结构化文本，再检查单个候选值。失败时返回 None。"""
    if not text or not text.strip():
        return None
    # 排除值两侧的引号。
    match = re.search(r"userhash\s*=\s*[\"']?([^;\"'\s]+)", text, re.IGNORECASE)
    if match:
        return match.group(1)
    try:
        data = json.loads(text.strip())
    except ValueError:
        data = None
    if isinstance(data, dict):
        for key in ("cookie", "userhash", "userHash"):
            value = data.get(key)
            if isinstance(value, str) and value:
                return value
    match = re.search(r'"cookie"\s*:\s*"([^"]+)"', text)
    if match:
        return match.group(1)
    bare = _bare_candidate(text)
    if bare:
        return bare
    # 从表格复制的文本可能带有列名，仅接受唯一候选项。
    values = [
        token
        for piece in re.split(r"[\s,;]+", text.strip())
        if (token := _bare_candidate(piece)) is not None
        and piece.strip().strip("\"'").lower() not in {"userhash", "cookie"}
    ]
    if len(values) == 1:
        return values[0]
    return None


# 此分支使用页面导航。站点的倒计时页依赖浏览器执行后续跳转，
# 仅获取 HTML 无法触发页面脚本或 meta refresh。
_FIND_APPLY_JS = r"""
(() => {
  const COOKIE_BASE = __COOKIE_BASE__;
  const state = {
    url: location.href,
    login: /\/Member\/User\/Index\/login\.html/i.test(location.pathname),
    jump: '',
    countdown: false,
    kind: 'other',
    href: '',
    ids: [],
    rows: 0,
    links: 0,
  };
  // 站点自己的 success() 页：<a id="href" href="...">；也有写成 meta refresh 的。
  const anchor = document.querySelector('a#href') || document.getElementById('href');
  let jump = anchor ? (anchor.getAttribute('href') || '') : '';
  if (!jump) {
    const meta = document.querySelector('meta[http-equiv="refresh" i]');
    const content = meta ? (meta.getAttribute('content') || '') : '';
    const hit = content.match(/url\s*=\s*['"]?([^'";]+)/i);
    if (hit) jump = hit[1];
  }
  const absolute = (raw) => {
    try { return new URL(raw, location.href).href; } catch (err) { return raw; }
  };
  if (jump) state.jump = absolute(jump);
  // 站点自己的倒计时页（真机上是「饼干切换成功!」+「页面自动跳转 等待时间：1」）：
  // userhash 是在**它跳完之后**那一跳的响应里由主站种下的。这一页上既没有 a#href
  // 也没有 meta refresh，认不出来就等于「没什么可等的」——调用方会直接去读饼干罐、
  // 再去导出页，把还在倒数的标签页拽走，那一跳就永远不发生了（复现截图：
  // 标签页停在倒计时页，程序却报「还没登录」）。
  const bodyText = (document.body ? document.body.innerText : '') || '';
  state.countdown = /等待时间|自动\s*跳转|跳转提示/.test(bodyText);
  // 列表行的「应用」链接：同一个 id 会有 switchTo 与 export 两个链接，
  // 只记 switchTo（应用）那个；最新申领的饼干排在列表最后，所以取最后一个 id。
  const actions = {};
  for (const link of document.querySelectorAll('a[href]')) {
    const raw = link.getAttribute('href') || '';
    const hit = raw.match(/Cookie\/(?:switchTo|export)\/id\/([^\/\s"'<]+)/i);
    if (!hit) continue;
    const id = hit[1].replace(/\.html$/i, '');
    if (!id) continue;
    state.links += 1;
    if (state.ids.indexOf(id) < 0) state.ids.push(id);
    if (/switchTo/i.test(raw) && !actions[id]) actions[id] = absolute(raw);
  }
  if (state.ids.length === 0) {
    // 兼容只有表格、没有链接的写法：每行第二个单元格是 id。
    for (const row of document.querySelectorAll('tr')) {
      const cells = row.querySelectorAll('td');
      if (cells.length < 2) continue;
      state.rows += 1;
      const text = (cells[1].textContent || '').trim();
      if (text && state.ids.indexOf(text) < 0) state.ids.push(text);
    }
  }
  const last = state.ids.length ? state.ids[state.ids.length - 1] : '';
  if (last) {
    state.href = actions[last] ||
      (COOKIE_BASE + 'switchTo/id/' + encodeURIComponent(last) + '.html');
  }
  if (state.login) state.kind = 'login';
  else if (state.jump || state.countdown) state.kind = 'jump';
  else if (last) state.kind = 'list';
  else if (state.rows) state.kind = 'empty';
  return state;
})()
"""

# 限制跳转次数，防止站点循环重定向。
MAX_COOKIE_JUMPS = 3
# 站点倒计时受脚本执行和网络延迟影响，等待时间需留有余量。
JUMP_WAIT_SECONDS = 8.0
# 落地响应可能晚于页面状态更新，短暂轮询以等待浏览器写入。
COOKIE_WAIT_SECONDS = 4.0
COOKIE_WAIT_POLL = 0.5
# 等待文档加载完成，避免将中间提示页误判为最终页面。
NAVIGATE_TIMEOUT = 10.0
# 导航期间的轮询间隔。
NAVIGATE_POLL = 0.25


def _cookie_action_base() -> str:
    """从站点常量推导操作接口的公共目录。"""
    prefix = COOKIE_LIST_PATH.rsplit("/", 1)[0]
    return f"{COOKIE_SITE}{prefix}/"


def build_find_apply_script() -> str:
    """生成只读 DOM 检查脚本，返回登录状态、跳转目标、列表信息和诊断计数。"""
    return _FIND_APPLY_JS.replace("__COOKIE_BASE__", json.dumps(_cookie_action_base()))


@dataclass(frozen=True)
class LeafCookie:
    """登录结果及供界面展示的失败原因。

    navigated 表示发生过导航或页面状态读取失败，供界面决定是否延后重试。
    """

    value: str | None = None
    detail: str = ""
    navigated: bool = False


def cookie_urls_for(session: "CDPSession") -> list[str]:
    """返回站点及当前页地址，兼顾域名和路径限制。"""
    urls = [f"{COOKIE_SITE}/", f"{COOKIE_SITE}{COOKIE_LIST_PATH}", "https://nmbxd1.com/"]
    try:
        current = (session.current_url() or "").strip()
    except Exception:  # noqa: BLE001  缺少当前地址时继续使用站点地址
        current = ""
    if current.startswith("http") and current not in urls:
        urls.append(current)
    return urls


def userhash_from_cookies(cookies: Iterable[dict]) -> str | None:
    """根据站点域名和格式筛选候选值。"""
    for cookie in cookies or []:
        if not isinstance(cookie, dict) or cookie.get("name") != "userhash":
            continue
        domain = str(cookie.get("domain") or "").strip().lower()
        if domain and "nmbxd1" not in domain:
            continue
        value = str(cookie.get("value") or "").strip()
        if value and looks_like_userhash(value):
            return value
    return None


def read_userhash_cookie(
    session: "CDPSession", urls: list[str] | None = None
) -> str | None:
    """只查询本地状态，缺失或读取失败时返回 None。"""
    try:
        cookies = read_site_cookies(session, urls)
    except Exception:  # noqa: BLE001  读取失败按未找到处理
        return None
    return userhash_from_cookies(cookies)


def _probe_http_json(url: str, timeout: float = 5.0) -> object:
    """检查已有窗口时只尝试一次，避免对每个窗口重复等待启动超时。"""
    from .cdp import _http_json_once

    return _http_json_once(url, timeout)


def window_userhash(ws_url: str, timeout: float = WINDOW_PROBE_TIMEOUT) -> str:
    """只读检查已有窗口的登录状态，供窗口复用时排序。

    窗口的启动顺序无法说明登录状态。检查期间不导航或操作页面，失败时返回空串。
    """
    names = globals()
    try:
        session = names["CDPSession"](
            ws_url,
            timeout=timeout,
            site_urls=list(SITE_URLS),
            http_json=_probe_http_json,
        )
    except Exception:  # noqa: BLE001  会话初始化失败
        return ""
    try:
        session.connect()
    except Exception:  # noqa: BLE001  连接失败或无可用标签页
        return ""
    try:
        return read_userhash_cookie(session) or ""
    except Exception:  # noqa: BLE001  读取期间窗口可能已关闭
        return ""
    finally:
        try:
            session.close()
        except Exception:  # noqa: BLE001  忽略断开连接时的异常
            pass


def _open_window_session(
    ws_url: str, timeout: float, *, browser_level: bool = False
) -> "CDPSession | None":
    """连接已有窗口，失败时返回 None。

    浏览器级操作需要保留原有端点，不能自动切换到页面标签。
    """
    names = globals()
    try:
        session = names["CDPSession"](
            ws_url,
            timeout=timeout,
            site_urls=list(SITE_URLS),
            http_json=_probe_http_json,
            browser_level=browser_level,
        )
    except Exception:  # noqa: BLE001  会话初始化失败
        return None
    try:
        session.connect()
    except Exception:  # noqa: BLE001  连接失败或无可用标签页
        return None
    return session


def _close_window_session(session: "CDPSession") -> None:
    """关闭临时连接，忽略关闭时的异常。"""
    try:
        session.close()
    except Exception:  # noqa: BLE001
        pass


def window_jar(ws_url: str, timeout: float = WINDOW_PROBE_TIMEOUT) -> list[dict]:
    """只读查询已有窗口的站点条目，保留当前页面。连接或读取失败时返回空列表。"""
    session = _open_window_session(ws_url, timeout)
    if session is None:
        return []
    try:
        raw = session.read_all_cookies()
    except Exception:  # noqa: BLE001  读取期间窗口可能已关闭
        return []
    finally:
        _close_window_session(session)
    return [
        item
        for item in (raw or [])
        if isinstance(item, dict)
        and "nmbxd" in str(item.get("domain") or "").strip().lower()
    ]


def live_window_jars(
    profile: Path,
    *,
    skip_port: int | None = None,
    timeout: float = WINDOW_PROBE_TIMEOUT,
) -> list[tuple[str, int, list[dict]]]:
    """汇总各程序窗口的站点状态，以便区分不同窗口的结果。

    skip_port 指定已检查的窗口，避免重复查询。枚举失败时返回空列表。
    """
    found: list[tuple[str, int, list[dict]]] = []
    try:
        candidates = live_browser_dirs(profile)
    except Exception:  # noqa: BLE001  窗口枚举失败不影响其他诊断
        return found
    for candidate in candidates:
        try:
            port, ws_path = _parse_devtools_file(
                (candidate / "DevToolsActivePort").read_text(
                    encoding="utf-8", errors="replace"
                )
            )
        except (OSError, CdpError):  # pragma: no cover  窗口可能在检查后关闭
            continue
        if not port or (skip_port is not None and int(port) == int(skip_port)):
            continue
        jar = window_jar(f"ws://127.0.0.1:{port}{ws_path}", timeout=timeout)
        found.append((candidate.name, int(port), jar))
    return found


def userhash_across_windows(
    profile: Path,
    *,
    skip_port: int | None = None,
    timeout: float = WINDOW_PROBE_TIMEOUT,
) -> tuple[str, list[str]]:
    """返回首个候选值和各窗口的名称摘要。缺少候选值时返回空串。

    候选值仍需服务端验证，摘要不得包含其内容。
    """
    value = ""
    notes: list[str] = []
    for name, port, jar in live_window_jars(profile, skip_port=skip_port, timeout=timeout):
        names = summarize_cookies(jar)
        note = f"端口{port} {name}：{names or '空'}"
        if not value:
            found = userhash_from_cookies(jar)
            if found:
                value = found
                note += "（userhash 在这一扇）"
        notes.append(note)
    return value, notes


def _looks_like_browser_endpoint(url: str) -> bool:
    """判断调试地址是否指向浏览器级端点。"""
    return "/devtools/browser" in str(url or "")


def _browser_endpoint(ws_url: str, timeout: float) -> str:
    """将页面调试地址转换为浏览器级端点。已有浏览器端点直接返回，失败时返回空串。"""
    text = str(ws_url or "").strip()
    if not text:
        return ""
    if _looks_like_browser_endpoint(text):
        return text
    parts = urllib.parse.urlsplit(text)
    host = parts.hostname or ""
    port = parts.port
    if not host or not port:
        return ""
    try:
        info = _probe_http_json(f"http://{host}:{port}/json/version", timeout)
    except Exception:  # noqa: BLE001  调试端口无响应
        return ""
    if isinstance(info, dict):
        got = str(info.get("webSocketDebuggerUrl") or "").strip()
        if got:
            return got
    return ""


def browser_level_jars(
    browser_ws_url: str,
    *,
    timeout: float = WINDOW_PROBE_TIMEOUT,
) -> list[tuple[str, list[dict]]]:
    """按浏览器上下文返回带标签的结果列表。

    同一浏览器的不同上下文各自隔离。连接失败时返回空列表，单个上下文
    读取失败仅跳过该项。
    """
    if not browser_ws_url:
        return []
    endpoint = _browser_endpoint(browser_ws_url, timeout)
    if not endpoint:
        return []
    session = _open_window_session(endpoint, timeout, browser_level=True)
    if session is None:
        return []
    jars: list[tuple[str, list[dict]]] = []
    try:
        try:
            jars.append(("默认", session.read_storage_cookies()))
        except Exception:  # noqa: BLE001  默认上下文不可用时继续检查其余上下文
            pass
        try:
            contexts = session.browser_context_ids()
        except Exception:  # noqa: BLE001  旧浏览器或页面级连接可能不支持此查询
            contexts = []
        for context_id in contexts:
            try:
                cookies = session.read_storage_cookies(context_id)
            except Exception:  # noqa: BLE001  上下文可能已关闭
                continue
            jars.append((f"上下文{context_id[:6]}", cookies))
    finally:
        _close_window_session(session)
    return jars


def browser_page_targets(
    browser_ws_url: str,
    *,
    timeout: float = WINDOW_PROBE_TIMEOUT,
) -> list[dict]:
    """返回页面目标及所属上下文，失败时返回空列表。

    普通标签页列表缺少上下文信息，无法判断同一浏览器中各页面的隔离关系。
    """
    if not browser_ws_url:
        return []
    endpoint = _browser_endpoint(browser_ws_url, timeout)
    if not endpoint:
        return []
    session = _open_window_session(endpoint, timeout, browser_level=True)
    if session is None:
        return []
    rows: list[dict] = []
    try:
        try:
            info = session.call("Target.getTargets", {})
        except Exception:  # noqa: BLE001  查询失败时省略此项
            return []
        raw = info.get("targetInfos") if isinstance(info, dict) else None
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict):
                continue
            if str(item.get("type") or "") != "page":
                continue
            rows.append(
                {
                    "url": str(item.get("url") or ""),
                    "context": str(item.get("browserContextId") or ""),
                    "targetId": str(item.get("targetId") or ""),
                    "ws": str(item.get("webSocketDebuggerUrl") or ""),
                }
            )
    finally:
        _close_window_session(session)
    return rows


def describe_page_targets(rows: list[dict]) -> list[str]:
    """格式化窗口诊断条目。每条包含序号、上下文缩写和截断后的页面地址。"""
    notes: list[str] = []
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            continue
        context = str(row.get("context") or "")
        where = f"上下文{context[:6]}" if context else "默认"
        url = str(row.get("url") or "").strip() or "空"
        notes.append(f"第{index}扇（{where}）{url[:60]}")
    return notes


def _cookie_names(cookies: list[dict]) -> str:
    """仅汇总 Cookie 名称并标注分区条目，不记录值。"""
    text = summarize_cookies(cookies)
    has_partition = any(
        isinstance(item, dict) and item.get("partitionKey") for item in cookies or []
    )
    if has_partition:
        return f"{text}（其中带分区的）" if text else "只有带分区的"
    return text or "空"


def browser_jar_witness(
    browser_ws_url: str,
    *,
    timeout: float = JAR_WITNESS_TIMEOUT,
) -> str:
    """汇总各上下文的 Cookie 名称和页面信息，供周期性诊断使用。

    省略无法读取的部分。完全不可用时返回空串，诊断失败不应影响登录。
    """
    if not browser_ws_url:
        return ""
    try:
        jars = browser_level_jars(browser_ws_url, timeout=timeout)
    except Exception:  # noqa: BLE001  诊断失败不影响登录
        return ""
    if not jars:
        return ""
    parts = [f"{label}={_cookie_names(cookies)}" for label, cookies in jars]
    try:
        rows = browser_page_targets(browser_ws_url, timeout=timeout)
    except Exception:  # noqa: BLE001
        rows = []
    if rows:
        parts.append("页=" + "；".join(describe_page_targets(rows)))
    return "｜".join(parts)


def userhash_across_contexts(
    browser_ws_url: str,
    *,
    timeout: float = WINDOW_PROBE_TIMEOUT,
) -> tuple[str, list[str]]:
    """返回额外浏览器上下文中的首个候选值及名称摘要。

    调用方已检查默认上下文，摘要不重复列出，也不包含候选值。
    """
    value = ""
    notes: list[str] = []
    for label, jar in browser_level_jars(browser_ws_url, timeout=timeout):
        if label == "默认":
            continue
        names = summarize_cookies(jar)
        note = f"{label}：{names or '空'}"
        if not value:
            found = userhash_from_cookies(jar)
            if found:
                value = found
                note += "（userhash 在这一份里）"
        notes.append(note)
    return value, notes


_LOGIN_DIAGNOSTIC_STEPS = ("按地址读", "整罐读", "页面JS", "浏览器级", "目标")


def _diagnostic_count(read: Callable[[], list]) -> dict:
    """只保留返回的条目数，异常也不记录原文或类型。"""
    try:
        rows = read()
    except Exception:  # noqa: BLE001
        return {"状态": "出错"}
    if type(rows) is not list:
        return {"状态": "出错"}
    return {"状态": "完成", "条目数": len(rows)}


def jar_dump(
    session: "CDPSession",
    *,
    page_urls: list[str] | None = None,
    browser_ws_url: str = "",
    profile_path: str = "",
    timeout: float = WINDOW_PROBE_TIMEOUT,
) -> dict:
    """返回登录诊断摘要。为兼容旧调用保留 profile_path，但不记录资料路径。

    浏览器级按返回的列表份数计，目标按页面数计。页面 JS 只记录步骤状态。
    """
    dump = {key: {"状态": "未执行"} for key in _LOGIN_DIAGNOSTIC_STEPS}
    urls = list(page_urls or [])
    if urls:
        dump["按地址读"] = _diagnostic_count(lambda: session.read_cookies(urls))
    dump["整罐读"] = _diagnostic_count(session.read_all_cookies)
    try:
        session.evaluate("document.cookie")
        session.evaluate("location.href")
        dump["页面JS"] = {"状态": "完成"}
    except Exception:  # noqa: BLE001
        dump["页面JS"] = {"状态": "出错"}
    if browser_ws_url:
        dump["浏览器级"] = _diagnostic_count(
            lambda: browser_level_jars(browser_ws_url, timeout=timeout)
        )
        dump["目标"] = _diagnostic_count(
            lambda: browser_page_targets(browser_ws_url, timeout=timeout)
        )
    return dump


def write_jar_dump(data: dict, *, stamp: str) -> Path:
    """在临时目录新建匿名诊断文件。保留 stamp 参数以兼容旧调用，文件名使用随机串。"""
    # 写入前按固定字段重建，防止旧格式或新增的原始字段被意外序列化。
    summary: dict[str, dict] = {}
    for key in _LOGIN_DIAGNOSTIC_STEPS:
        item = data.get(key) if type(data) is dict else None
        status = item.get("状态") if type(item) is dict else None
        if type(status) is not str or status not in ("完成", "出错"):
            summary[key] = {"状态": "未执行"}
            continue
        summary[key] = {"状态": status}
        count = item.get("条目数")
        if status == "完成" and key != "页面JS" and type(count) is int and 0 <= count <= 9999:
            summary[key]["条目数"] = count
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", prefix="xdao-登录诊断-", suffix=".json", delete=False,
    ) as handle:
        json.dump(summary, handle, ensure_ascii=False, indent=2)
        return Path(handle.name)


def _page_state(session: "CDPSession") -> dict:
    """返回页面状态，无法识别或读取时返回空字典。"""
    raw = session.evaluate(build_find_apply_script())
    try:
        state = json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001  浏览器返回的页面状态无效
        return {}
    return state if isinstance(state, dict) else {}


def _navigate(session: "CDPSession", url: str) -> str:
    """导航并返回最终地址。切换文档时页面求值可能暂时失败，需继续轮询加载状态。"""
    session.call("Page.navigate", {"url": url}, timeout=NAVIGATE_TIMEOUT)
    deadline = time.monotonic() + NAVIGATE_TIMEOUT
    href = ""
    while time.monotonic() < deadline:
        time.sleep(NAVIGATE_POLL)
        try:
            ready = (session.evaluate("document.readyState") or "").strip()
            href = session.evaluate("location.href") or href
        except CdpError:
            continue
        if ready == "complete":
            return href
    return href


def _follow_jumps(
    session: "CDPSession", state: dict, hops: int, *, budget: float | None = None
) -> tuple[dict, int]:
    """在时间预算和最大跳转次数内等待站点跳转。

    若页面提供明确目标，直接导航。仅显示倒计时的页面需等站点脚本执行，
    过早导航会中断后续请求。默认等待时间在调用时读取，便于测试调整。
    """
    if budget is None:
        budget = JUMP_WAIT_SECONDS
    deadline = time.monotonic() + budget
    while hops < MAX_COOKIE_JUMPS and time.monotonic() < deadline:
        jump = str(state.get("jump") or "")
        if jump:
            hops += 1
            _navigate(session, jump)
            state = _page_state(session)
            continue
        if not state.get("countdown"):
            return state, hops
        time.sleep(NAVIGATE_POLL)
        try:
            fresh = _page_state(session)
        except CdpError:
            continue  # 导航切换文档时继续轮询
        if fresh:
            state = fresh
    return state, hops


def _wait_for_cookie(
    session: "CDPSession", urls: list[str] | None = None, *, budget: float | None = None
) -> str | None:
    """在指定时间内等待浏览器更新登录状态，避免过早导航中断尚未完成的跳转。

    默认等待时间在调用时读取，便于测试调整。
    """
    if budget is None:
        budget = COOKIE_WAIT_SECONDS
    deadline = time.monotonic() + budget
    while True:
        value = read_userhash_cookie(session, urls)
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(COOKIE_WAIT_POLL)


def _page_text(session: "CDPSession") -> str:
    """返回当前页面的可见文本，兼容纯文本导出页。"""
    try:
        return session.evaluate("document.body ? document.body.innerText : ''") or ""
    except CdpError:
        return ""


def userhash_from_export_text(text: str) -> str | None:
    """兼容客户端支持的三种导出响应格式。"""
    body = (text or "").strip()
    if not body:
        return None
    try:
        data = json.loads(body)
    except Exception:  # noqa: BLE001  非 JSON 响应继续按文本解析
        data = None
    if isinstance(data, dict):
        candidate = str(data.get("cookie") or "").strip()
        if candidate and looks_like_userhash(candidate):
            return candidate
    for pattern in (r"userhash=([^;\"'\s]+)", r"\"cookie\"\s*:\s*\"([^\"]+)\""):
        hit = re.search(pattern, body)
        if hit:
            candidate = hit.group(1).strip()
            if candidate and looks_like_userhash(candidate):
                return candidate
    return None


def fetch_leaf_cookie(
    session: "CDPSession",
    urls: list[str] | None = None,
    *,
    navigate: bool = True,
    waiting_for_login: bool = True,
) -> LeafCookie:
    """获取站点登录结果，失败时通过 LeafCookie.detail 提供界面提示。

    navigate=False 时仅检查当前页面和本地状态，避免中断用户输入或触发循环跳转。
    允许导航时先等待站点跳转完成，再处理列表中的最后一项并等待浏览器状态更新。

    waiting_for_login 为真时保留登录表单。尝试应用后若站点自动返回登录页，
    调用方可关闭此保护，避免一直停留在等待输入的分支。
    """
    try:
        if not navigate:
            value = read_userhash_cookie(session, urls)
            if value:
                return LeafCookie(value, "")
            # 只读模式仍需检查表单状态，区分等待用户输入和其他失败。
            try:
                state = _page_state(session)
            except CdpError:
                state = {}
            if (state.get("kind") == "login" or state.get("login")) and waiting_for_login:
                return LeafCookie(None, "这个窗口里还没登录（页面停在登录页）：先在里面登录 X 岛。")
            page_url = str(state.get("url") or "")
            host = urllib.parse.urlsplit(page_url).hostname or ""
            if host and "nmbxd1" not in host:
                return LeafCookie(
                    None, f"浏览器窗口里现在打开的不是 X 岛（{host}），先在里面对 X 岛登录。"
                )
            return LeafCookie(
                None,
                # 缓存页面可能仍显示上次登录的列表。
                "自动取饼干这条路试过了：浏览器里还是没有 userhash。"
                "你现在看到的页面可能是上次登录留下的缓存——请在这个窗口里回登录页，"
                "重新提交账号密码验证码。",
            )
        state = _page_state(session)
        if (state.get("kind") == "login" or state.get("login")) and waiting_for_login:
            return LeafCookie(None, "这个窗口里还没登录（页面停在登录页）：先在里面登录 X 岛。")
        page_url = str(state.get("url") or "")
        host = urllib.parse.urlsplit(page_url).hostname or ""
        if host and "nmbxd1" not in host:
            return LeafCookie(None, f"浏览器窗口里现在打开的不是 X 岛（{host}），先在里面对 X 岛登录。")
        state, hops = _follow_jumps(session, state, 0)
        if state.get("login") and waiting_for_login:
            # 返回实际导航状态，供界面控制重试间隔。
            return LeafCookie(
                None, "跟着站点的跳转回到了登录页 —— 这个窗口里的登录没成。", hops > 0
            )
        if not state.get("ids") and COOKIE_LIST_PATH not in str(state.get("url") or ""):
            # 论坛和用户首页通常不含列表，需导航到列表页。
            _navigate(session, f"{COOKIE_SITE}{COOKIE_LIST_PATH}")
            state, hops = _follow_jumps(session, _page_state(session), hops)
            if state.get("login"):
                return LeafCookie(
                    None, "打开「饼干」页被弹回了登录页 —— 这个窗口里的登录没成。", True
                )
        ids = [str(item) for item in (state.get("ids") or []) if str(item).strip()]
        if not ids:
            rows = int(state.get("rows") or 0)
            links = int(state.get("links") or 0)
            if state.get("kind") == "empty" or (rows == 0 and links == 0):
                return LeafCookie(
                    None, "「饼干」页里没有可以应用的饼干（这个账号可能还没领过一块）。", True
                )
            return LeafCookie(
                None, f"「饼干」页的写法没认出来（{rows} 行 / {links} 个链接）。", True
            )
        last = ids[-1]
        href = str(state.get("href") or "") or (
            f"{_cookie_action_base()}switchTo/id/{urllib.parse.quote(last)}.html"
        )
        _navigate(session, href)
        state, hops = _follow_jumps(session, _page_state(session), hops)
        # 等待最终响应完成后再判断结果。
        value = _wait_for_cookie(session, urls)
        if value:
            return LeafCookie(value, "", True)
        _navigate(
            session, f"{_cookie_action_base()}export/id/{urllib.parse.quote(last)}.html"
        )
        state, hops = _follow_jumps(session, _page_state(session), hops)
        value = userhash_from_export_text(_page_text(session))
        if value:
            return LeafCookie(value, "", True)
        return LeafCookie(None, "应用了饼干，但浏览器里始终没出现 userhash。", True)
    except CdpError as exc:
        return LeafCookie(None, f"跟浏览器打交道时出错：{exc}", True)


def apply_leaf_cookie(session: "CDPSession") -> str | None:
    """兼容仅返回值的旧接口。需要失败原因时使用 fetch_leaf_cookie。"""
    return fetch_leaf_cookie(session).value


def named_userhash_entries(cookies: Iterable[dict]) -> list[dict]:
    """仅匹配名称和域，便于诊断时区分条目缺失与格式无效。"""
    found: list[dict] = []
    for cookie in cookies or []:
        if not isinstance(cookie, dict) or cookie.get("name") != "userhash":
            continue
        domain = str(cookie.get("domain") or "").strip().lower()
        if domain and "nmbxd1" not in domain:
            continue
        found.append(cookie)
    return found


def read_site_cookies(session: "CDPSession", urls: list[str] | None = None) -> list[dict]:
    """汇总站点范围内的 Cookie，按名称、域和路径去重。

    各浏览器版本的过滤行为可能不同，合并结果可减少遗漏。按地址读取失败时
    向调用方报告错误，以区分读取异常和未登录。补充读取失败保留已有结果。
    """
    cookies = session.read_cookies(list(urls) if urls else cookie_urls_for(session))
    merged = [item for item in (cookies or []) if isinstance(item, dict)]
    seen = {
        (str(item.get("name")), str(item.get("domain")), str(item.get("path")))
        for item in merged
    }
    try:
        whole = session.read_all_cookies()
    except Exception:  # noqa: BLE001  补充查询失败时保留已有结果
        whole = []
    for item in whole or []:
        if not isinstance(item, dict):
            continue
        domain = str(item.get("domain") or "").strip().lower()
        if "nmbxd" not in domain:
            continue
        key = (str(item.get("name")), str(item.get("domain")), str(item.get("path")))
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    # 页面无法访问 HttpOnly 条目，此处仅补充结果，读取失败不影响已有数据。
    for item in read_page_document_cookies(session):
        key = (str(item.get("name")), str(item.get("domain")), str(item.get("path")))
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return merged


def parse_document_cookie(text: str, host: str) -> list[dict]:
    """将页面返回的文本规范化为与 CDP 一致的条目。

    仅按首个等号分隔。页面未提供域和路径，以当前主机和根路径作为合并键。
    """
    entries: list[dict] = []
    for chunk in str(text or "").split(";"):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        name, _, value = chunk.partition("=")
        name = name.strip()
        if not name:
            continue
        entries.append(
            {"name": name, "value": value.strip(), "domain": host, "path": "/"}
        )
    return entries


def read_page_document_cookies(session: "CDPSession") -> list[dict]:
    """仅在站内页面执行补充读取，失败时返回空列表。"""
    try:
        current = str(session.current_url() or "")
    except Exception:  # noqa: BLE001
        return []
    host = urllib.parse.urlsplit(current).hostname or ""
    if "nmbxd1" not in host:
        return []
    try:
        raw = session.evaluate("document.cookie")
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(raw, str) or not raw:
        return []
    return parse_document_cookie(raw, host)


_STORAGE_SCAN_SCRIPT = (
    "JSON.stringify({l:Object.fromEntries(Object.entries(localStorage)),"
    "s:Object.fromEntries(Object.entries(sessionStorage))})"
)


def userhash_from_page_storage(session: "CDPSession") -> str:
    """检查当前页面的本地状态，失败时返回空串。候选值仍需由服务端验证。"""
    try:
        raw = session.evaluate(_STORAGE_SCAN_SCRIPT)
    except Exception:  # noqa: BLE001  页面不可用时返回空串
        return ""
    if not isinstance(raw, str) or not raw:
        return ""
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(data, dict):
        return ""
    preferred: list[str] = []
    others: list[str] = []
    for area in ("l", "s"):
        store = data.get(area)
        if not isinstance(store, dict):
            continue
        for key, value in store.items():
            text = str(value or "").strip()
            if not text:
                continue
            label = str(key).lower()
            if "hash" in label or "user" in label or "token" in label:
                preferred.append(text)
            else:
                others.append(text)
    for text in preferred + others:
        if looks_like_userhash(text):
            return text
    return ""


def summarize_cookies(cookies: Iterable[dict]) -> str:
    """仅汇总 Cookie 名称供界面诊断使用，禁止记录值。"""
    names: list[str] = []
    for item in cookies or ():
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if name and name not in names:
            names.append(name)
    return "、".join(names)


def jar_forensics(
    session: "CDPSession",
    jar_tag: str = "",
    link_tag: str = "",
    windows_tag: str = "",
    stale_tag: str = "",
    procs_tag: str = "",
    contexts_tag: str = "",
    pages_tag: str = "",
    jar_path: str = "",
) -> str:
    """为运行日志汇总各读取步骤的结果，区分页面、浏览器上下文和窗口差异。

    仅记录 Cookie 名称、计数和必要属性，禁止写入值。未过滤的总数和属性用于判断
    域或分区限制是否影响结果。单独列出存储读取，便于比较各接口的返回范围。

    逐窗检查即使没有其他窗口也显示结果。调用方可补充端口、失效窗口、共用目录的
    进程、非默认上下文和所属页面。相同目录名可能指向不同位置，因此允许附加路径。
    此日志可能包含页面地址和本机路径，分享前需脱敏。匿名诊断文件由 jar_dump
    和 write_jar_dump 单独生成。
    """
    parts: list[str] = []
    try:
        url = str(session.current_url() or "")
    except Exception as exc:  # noqa: BLE001
        url = f"<读不到（{type(exc).__name__}）>"
    parts.append(f"挂={url[:70]}")
    try:
        pages = session.list_page_targets()
    except Exception as exc:  # noqa: BLE001  明确标记读取失败
        parts.append(f"页=读不到（{type(exc).__name__}）")
    else:
        shown = "｜".join(
            (str(item.get("url") or "").strip() or "空")[:60]
            for item in (pages if isinstance(pages, list) else [])[:4]
            if isinstance(item, dict)
        )
        total = len(pages) if isinstance(pages, list) else 0
        parts.append(f"页={total}（{shown or '空'}）")
    link = str(link_tag or "").strip()
    if link:
        parts.append(f"接={link[:40]}")
    tag = str(jar_tag or "").strip()
    if tag:
        parts.append(f"罐={tag[:40]}")
    try:
        names = summarize_cookies(session.read_cookies(cookie_urls_for(session)))
        parts.append(f"按地址读={names or '空'}")
    except Exception as exc:  # noqa: BLE001
        parts.append(f"按地址读=出错（{type(exc).__name__}）")
    raw: list[dict] | None = None
    try:
        raw = [
            item
            for item in (session.read_all_cookies() or [])
            if isinstance(item, dict)
        ]
    except Exception as exc:  # noqa: BLE001
        parts.append(f"整罐读=出错（{type(exc).__name__}）")
    if raw is not None:
        whole = [
            item
            for item in raw
            if "nmbxd" in str(item.get("domain") or "").strip().lower()
            or not str(item.get("domain") or "").strip()
        ]
        parts.append(f"整罐读={summarize_cookies(whole) or '空'}")
        parts.append(f"全罐={len(raw)}")
        leaves = [
            item for item in raw if str(item.get("name") or "") == "userhash"
        ]
        if not leaves:
            parts.append("原始userhash=无")
        else:
            desc = "、".join(
                "域={}路={}{}{}".format(
                    item.get("domain") or "空",
                    item.get("path") or "/",
                    "HttpOnly" if item.get("httpOnly") else "",
                    "分区" if item.get("partitionKey") else "",
                )
                for item in leaves[:3]
            )
            parts.append(f"原始userhash={len(leaves)}块（{desc}）")
    try:
        stored = [
            item
            for item in (session.read_storage_cookies() or [])
            if isinstance(item, dict)
        ]
        parts.append(f"存储读={summarize_cookies(stored) or '空'}")
    except Exception as exc:  # noqa: BLE001
        parts.append(f"存储读=出错（{type(exc).__name__}）")
    try:
        parts.append(f"页面JS={summarize_cookies(read_page_document_cookies(session)) or '空'}")
    except Exception as exc:  # noqa: BLE001
        parts.append(f"页面JS=出错（{type(exc).__name__}）")
    try:
        parts.append(f"合并={summarize_cookies(read_site_cookies(session)) or '空'}")
    except Exception as exc:  # noqa: BLE001
        parts.append(f"合并=出错（{type(exc).__name__}）")
    windows = str(windows_tag or "").strip()
    parts.append(f"逐窗={windows[:200] if windows else '没有别的活窗口'}")
    stale = str(stale_tag or "").strip()
    if stale:
        parts.append(f"哑窗={stale[:120]}")
    procs = str(procs_tag or "").strip()
    if procs:
        parts.append(f"同罐进程={procs[:24]}")
    contexts = str(contexts_tag or "").strip()
    if contexts:
        parts.append(f"别路={contexts[:200]}")
    pages = str(pages_tag or "").strip()
    if pages:
        parts.append(f"窗口={pages[:200]}")
    path = str(jar_path or "").strip()
    if path:
        parts.append(f"罐路径={path[:160]}")
    return "｜".join(parts)


def apply_leaf_cookie_over_http(
    cookies: Iterable[dict],
    *,
    client=None,
    timeout: float = 20.0,
    user_agent: str = "",
) -> LeafCookie:
    """使用 HTTP 客户端处理站点操作，避免在用户正在操作的标签页中重复导航。

    user_agent 为空时沿用客户端默认设置。测试可注入 client。网络或服务端错误
    通过结果的 detail 字段反馈给界面。
    """
    from .client import XdaoClient, XdaoError

    session_client = (
        client
        if client is not None
        else XdaoClient(timeout=timeout, user_agent=user_agent or None)
    )
    try:
        session_client.import_cookies(cookies)
        value = session_client.apply_cookie()
    except XdaoError as exc:
        return LeafCookie(None, str(exc))
    except Exception as exc:  # noqa: BLE001  将网络异常转换为界面提示
        return LeafCookie(None, f"走 HTTP 领饼干时出错：{exc}")
    return LeafCookie(value, "")


def read_user_agent(session: "CDPSession") -> str:
    """返回浏览器的 User-Agent，读取失败时返回空串，允许客户端沿用默认设置。"""
    try:
        return str(session.evaluate("navigator.userAgent") or "").strip()
    except Exception:  # noqa: BLE001  文档切换期间读取可能失败
        return ""


def build_page_fetch_script(url: str) -> str:
    """生成后台同源 GET 脚本，保留当前文档。

    浏览器会跟随 HTTP 重定向。对于返回成功状态的站点倒计时页，调用方需判断后续跳转。
    结果为包含地址、状态码和正文的 JSON 字符串，失败时附带错误信息。
    """
    return (
        "(async () => {"
        "  try {"
        f"    const r = await fetch({json.dumps(url)}, "
        "{credentials: 'same-origin', redirect: 'follow'});"
        "    const t = await r.text();"
        "    return JSON.stringify({url: r.url, status: r.status, text: t});"
        "  } catch (e) {"
        "    return JSON.stringify({url: '', status: 0, text: '', error: String(e)});"
        "  }"
        "})()"
    )


def _fetch_in_page(session: "CDPSession", url: str) -> dict | None:
    """返回页面请求结果，包括请求错误。脚本执行或结果解析失败时返回 None。"""
    try:
        raw = session.evaluate(build_page_fetch_script(url), True)
    except Exception:  # noqa: BLE001  内容安全策略或文档切换可能导致脚本执行失败
        return None
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001  响应结构无效
        return None
    if not isinstance(data, dict) or "text" not in data:
        return None
    return data


WATCH_BANNER_ID = "__xdaoWatchBanner"


def build_watch_banner_script(stamp: str = "", port: int | None = None) -> str:
    """生成站内登录横幅，在窗口底部提示用户登录及返回方式。

    重复执行时更新已有横幅，避免保留上次登录的窗口号和端口。仅关闭按钮接收点击，
    避免遮挡站点操作。登录完成后移除横幅，显示或移除失败均不应中断登录。
    """
    text = "X 岛串导出 · 请在此窗口登录。登录后会自动返回导出工具。"
    stamp = str(stamp or "").strip()
    if stamp:
        tail = f"【窗口号 {stamp}"
        if port:
            tail = f"{tail} · 端口{int(port)}"
        text = f"{text}{tail}】"
    return (
        "(() => {\n"
        f"  const id = {json.dumps(WATCH_BANNER_ID)};\n"
        f"  const text = {json.dumps(text, ensure_ascii=False)};\n"
        "  try {\n"
        "    if (!document.documentElement) return 'skip';\n"
        "    if (location.protocol.indexOf('http') !== 0) return 'skip';\n"
        "    if (location.hostname.indexOf('nmbxd1') < 0) return 'off-site';\n"
        "    const existing = document.getElementById(id);\n"
        "    if (existing) {\n"
        "      const label = existing.querySelector('span');\n"
        "      if (label && label.textContent !== text) label.textContent = text;\n"
        "      return 'present';\n"
        "    }\n"
        "    const bar = document.createElement('div');\n"
        "    bar.id = id;\n"
        "    bar.setAttribute('style', 'position:fixed;left:0;right:0;bottom:0;z-index:2147483647;"
        "background:#b45309;color:#ffffff;font:12px/1.5 sans-serif;padding:3px 26px 3px 10px;"
        "text-align:center;box-shadow:0 -2px 8px rgba(0,0,0,0.35);pointer-events:none;');\n"
        "    const label = document.createElement('span');\n"
        "    label.textContent = text;\n"
        "    const close = document.createElement('button');\n"
        "    close.textContent = '×';\n"
        "    close.title = '收起这条横条（程序还在读这扇窗）';\n"
        "    close.setAttribute('style', 'pointer-events:auto;position:absolute;right:4px;"
        "top:50%;transform:translateY(-50%);background:transparent;border:0;color:#ffffff;"
        "font:15px/1 sans-serif;cursor:pointer;padding:2px 6px;');\n"
        "    close.onclick = function () { try { bar.remove(); } catch (e) { } };\n"
        "    bar.appendChild(label);\n"
        "    bar.appendChild(close);\n"
        "    document.documentElement.appendChild(bar);\n"
        "    return 'added';\n"
        "  } catch (e) { return 'err'; }\n"
        "})()"
    )


def build_remove_watch_banner_script() -> str:
    """生成登录完成后移除横幅的脚本。"""
    return (
        "(() => {\n"
        f"  const id = {json.dumps(WATCH_BANNER_ID)};\n"
        "  try {\n"
        "    const el = document.getElementById(id);\n"
        "    if (!el) return 'absent';\n"
        "    el.remove();\n"
        "    return 'removed';\n"
        "  } catch (e) { return 'err'; }\n"
        "})()"
    )


def ensure_watch_banner(session: "CDPSession", stamp: str = "", port: int | None = None) -> str:
    """显示或更新当前标签页的登录横幅，返回操作状态，忽略显示异常。"""
    try:
        return str(session.evaluate(build_watch_banner_script(stamp, port)))
    except Exception:  # noqa: BLE001  横幅异常不影响登录
        return ""


def remove_watch_banner(session: "CDPSession") -> str:
    """移除当前标签页的登录横幅，忽略移除异常。"""
    try:
        return str(session.evaluate(build_remove_watch_banner_script()))
    except Exception:  # noqa: BLE001  横幅异常不影响登录
        return ""


def apply_leaf_cookie_in_browser(
    session: "CDPSession", urls: list[str] | None = None
) -> LeafCookie:
    """在页面后台按站点流程处理列表、应用与导出，保留原标签页。

    跳转目标可能为相对地址，需按当前响应地址解析。失败时返回原因，由调用方决定
    是否改用 HTTP 客户端。
    """
    from .client import XdaoClient  # 局部导入：避开与 client 的循环依赖

    try:
        current = str(session.current_url() or "")
    except Exception:  # noqa: BLE001  当前地址不可用
        current = ""
    if not current:
        return LeafCookie(None, "浏览器窗口里现在没有可读的页面，页面内领饼干这条路走不了。")
    host = urllib.parse.urlsplit(current).hostname or ""
    if "nmbxd1" not in host:
        # 空白页和无主机名的文档缺少站内同源上下文，应与登录失效区分。
        return LeafCookie(
            None,
            f"程序挂的这个标签现在不在 X 岛页面（{current[:120]}），先等它回到站内再领。",
        )

    index_url = f"{_cookie_action_base()}index.html"
    page = _fetch_in_page(session, index_url)
    if page is None:
        return LeafCookie(None, "在浏览器页面里问「饼干」列表没问动（页面可能正在换地址）。")
    final_url = str(page.get("url") or index_url)
    text = str(page.get("text") or "")
    hops = 0
    while hops < MAX_COOKIE_JUMPS:
        target = XdaoClient.jump_page_url(text)
        if not target:
            break
        nxt = _fetch_in_page(session, urllib.parse.urljoin(final_url, target))
        if nxt is None:
            return LeafCookie(None, "跟着站点的「跳转提示」页走时，页面内 fetch 没问动。")
        page = nxt
        final_url = str(page.get("url") or final_url)
        text = str(page.get("text") or "")
        hops += 1

    ids = re.findall(r"Cookie/(?:switchTo|export)/id/([^/\s\"'<]+)", text)
    if not ids:
        # 兼容无链接的表格布局，第二列为条目编号。
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", text, flags=re.S):
            cells = re.findall(r"<td[^>]*>(.*?)</td>", row, flags=re.S)
            if len(cells) >= 2:
                candidate = re.sub(r"<[^>]+>", "", cells[1]).strip()
                if candidate:
                    ids.append(candidate)
    if not ids:
        if "login" in final_url:
            message = XdaoClient.jump_page_message(text)
            detail = f"X 岛回话：{message}。" if message else "X 岛把页面弹回了登录页。"
            return LeafCookie(
                None,
                f"在浏览器页面里问「饼干」列表也被弹回了登录页（{detail}）—— "
                "这个窗口里的登录没成。请重新登录。",
            )
        message = XdaoClient.jump_page_message(text)
        if message:
            return LeafCookie(None, f"浏览器页面里没能读到「饼干」列表（X 岛回话：{message}）。")
        return LeafCookie(
            None, "浏览器页面里的「饼干」列表没认出可应用的饼干（这个账号可能还没领过一块）。"
        )

    cookie_id = re.sub(r"\.html?$", "", ids[0], flags=re.IGNORECASE)
    # 请求失败时站点可能已经完成更新，继续检查最终结果。
    _fetch_in_page(session, f"{_cookie_action_base()}switchTo/id/{cookie_id}.html")
    export = _fetch_in_page(session, f"{_cookie_action_base()}export/id/{cookie_id}.html")
    value = userhash_from_export_text(str(export.get("text") or "")) if export else None
    if not value:
        value = read_userhash_cookie(session, urls)
    if value:
        return LeafCookie(value, "")
    return LeafCookie(None, "浏览器里应用了饼干，可导出页正文和罐里都没看到 userhash。")
