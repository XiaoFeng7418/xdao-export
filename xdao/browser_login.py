"""在自己熟悉的浏览器里登录，再由程序把 userhash 取回来。

独立设置该模块的原因是：程序需要 userhash 才能取串，而它只存在浏览器的 cookie 里。
原本只能让用户按 F12、翻开发者工具、复制 cookie —— 对普通用户来说这一步最容易卡死。
这里换个路子：程序用系统自带的 Edge/Chrome 打开一个**独立用户目录**的窗口，
用户在窗口里正常登录，程序通过 Chrome DevTools Protocol（CDP）把 cookie 读走，
顺便自动「应用一块饼干」把 userhash 落到这个会话里。

Chrome 与 Edge 都是 Chromium，CDP 协议完全一致，所以同一套实现同时支持两者。

协议层刻意只用标准库：CDP 需要的只是一次 HTTP 升级握手加几条文本帧，
socket + base64 + hashlib + struct 就够；多一个第三方依赖，打包体积和
「装不上」的风险都要跟着涨。帧协议与 CDP 会话本身在 :mod:`xdao.cdp` 里
（PDF 渲染也走同一条通道），窗口与进程生命周期在 :mod:`xdao.browser`。
本模块保留登录流程、接口接线和兼容导出。

本模块只做逻辑，不含任何界面代码（界面层见 gui.py）。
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

#: 关掉 Edge 的「隐式登录」和同步（v0.17.7）。程序起的是全新的一次性资料目录，
#: 可 Edge 会拿Windows 登录账号自动登录、同时把云端数据同步进来 —— 表现是窗口里
#: 弹出「正在同步浏览数据」、自动填充里出现云端保存的密码，整罐里也多出 msn/bing
#: 一堆饼干。2026-10-25 实测：不加这两个开关，新窗 9 秒内整罐 11 块里 10 块是微软
#: 家族的；加上之后只剩站点自己的那块。
_DISABLE_FEATURES = "Translate,msImplicitSignin"
# 收进程树时走哪条路（taskkill / kill）。写成模块级常量、测试改它，而不是去改
# ``os.name``：``os`` 是全局共享的模块对象，改 ``os.name`` 会同时改掉 ``pathlib``
# 的行为（它按 ``os.name`` 在模块级决定 ``Path`` 用哪个具体类）；Linux 上一边把
# ``os.name`` 改成 "nt" 一边有小用例失败，pytest 格式化失败信息时构造 ``WindowsPath``
# 就会直接 `NotImplementedError`，把真正的失败盖成 INTERNALERROR。
_IS_WINDOWS = os.name == "nt"
COOKIE_LIST_PATH = "/Member/User/Cookie/index.html"
COOKIE_SITE = "https://www.nmbxd1.com"

# 浏览器的调试端口文件是先创建、后写入的，读到半截要接着等，所以轮询间隔取小一点。
_POLL_INTERVAL = 0.2
# 关浏览器时先 terminate 给足它写盘的时间，超时才 kill。
_STOP_GRACE = 8.0
# 删临时资料目录时最多等多久（浏览器刚退出时句柄还没松，删不掉就再试）。
# 和 updater._remove_tree 一样：删掉就立刻返回，只有真删不掉才耗满。
TEMP_PROFILE_WAIT = 3.0
#: 启动进程先退出、窗口留下来时，最多等多久让它把端口接上（秒，v0.17.4）。
#: 实际运行环境 2026-10-18：一次点击 16 秒里起了五扇窗 —— 每次都被判成「刚起来就退出」，
#: 而窗口其实活着，只是被 Popen 记下的那个进程先行交棒退出了。
RELAUNCH_GRACE = 8.0
#: 删临时目录前要不要先把「命令行里带这个目录」的浏览器进程收掉（见
#: :func:`_kill_processes_using_profile`）。用例会把它改成 False —— 那一手要真起
#: 一个 powershell，不该在每个用例里跑一遍。
#: 让 powershell 按 UTF-8 回话（v0.14.0）。中文 Windows 上 powershell 5.1 的 stdout 是
#: ANSI/GBK 代码页，而这几处一律按 UTF-8 解码 —— 于是带中文的资料目录会变成 `D:\С����\…`
#: 这种乱码（v0.13.51 实际运行环境详单里的「罐路径」段就是这样）。在脚本开头钉一句输出编码，
#: 解码那侧不用动。
_PS_UTF8 = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"


def _decode_ps_output(raw: bytes | str) -> str:
    """解 powershell 的回话：先按 UTF-8，解出替换符再按系统代码页解一次。

    脚本里已经钉了 ``[Console]::OutputEncoding``，但 Windows PowerShell 5.1 在
    **stdout 被重定向**时并不总听这一句（运行环境反馈：带中文的资料目录回来仍是乱码，
    也就是技术债里那条「``profile_of_process`` 中文乱码待实际环境验证」）。只钉脚本是
    「指望对方听话」，这里再补一手「不管对方按什么编码回，都尽量解对」：

    * UTF-8 能干净解出来 → 就是它；
    * 出现 ``\\ufffd``（替换符）说明其实不是 UTF-8，按 ``gbk``（中文 Windows 的
      系统代码页）再解一次；``mbcs`` 在非 Windows 上不存在，解不到就退回 UTF-8 的结果。

    ``str`` 直接原样返回：用例里的替身回话是字符串，不必为了这一手把替身也改成 bytes。
    """
    if isinstance(raw, str):
        return raw
    text = raw.decode("utf-8", errors="replace")
    if "\ufffd" not in text:
        return text
    for encoding in ("gbk", "mbcs"):
        try:
            return raw.decode(encoding, errors="replace")
        except LookupError:  # pragma: no cover —— 只有非 Windows 上会走到
            continue
    return text

_KILL_PROFILE_PROCESSES = _IS_WINDOWS
#: 普查要不要再问操作系统一遍「谁此刻用着项目家的资料目录」（见 :func:`program_profile_dirs`）。
#: 端口普查只认「名字猜得到」的目录（:func:`live_browser_dirs`）：备用目录的名字带着
#: **当时那个进程**的 PID 和时间戳，新进程猜不出 —— 实际复现时的「饼干窗硬刷新不弹回、
#: 对账却 页=1」就是这么来的。当时还有另一半原因：``_launch`` 会同时把目标目录里那份
#: ``DevToolsActivePort`` 删掉（怕读到上次崩溃留下的过期端口），而那一眼可能正删在
#: **一扇还开着的窗**头上；v0.13.38 起不改别人的文件了，那份端口文件一律留着。
#: 用例会把它换成 False（或直接换掉函数本身）：这一手要真起一个 powershell。
_PROCESS_CENSUS = _IS_WINDOWS
# 多扇窗里挑一扇复用时（见 :meth:`LoginBrowser._order_by_login`），问一扇窗「罐里有没有
# userhash」的预算：够连上、够读一次饼干，又不至于让「哪扇登录过」这个问题拖慢开窗。
# 只连本地调试端口、只读饼干，不动用户正看着的那一页。
WINDOW_PROBE_TIMEOUT = 3.0
# 「现场」那一行（见 :func:`browser_jar_witness`）的预算：它每隔十几秒就要问一遍浏览器端点，
# 而它**只是证据** —— 不能反过来把 1.5 秒一轮的登录读循环拖慢。问不出来就少写一段。
JAR_WITNESS_TIMEOUT = 1.5
# 判断「裸粘贴」的字符集：整段的粘贴不会只由这些字符组成，因此能挡掉 HTML/JSON 残渣。
_BARE_VALUE_RE = re.compile(r"^[A-Za-z0-9._~+/=-]+$")
# 「浏览器刚起来就退出了」这句错误文案里的固定部分：启动失败与读调试接口失败的
# 两处提示都带着它，``_dead_on_startup`` 靠它认出这一类失败（换目录、换浏览器重试）。
_DEAD_ON_STARTUP_MARKER = "刚起来就退出了"


def _site_host() -> str:
    """站点的域名，用来判断「当前页面是否已经在站内」。"""
    return urllib.parse.urlsplit(COOKIE_SITE).hostname or ""


def ensure_login_page(session: "CDPSession") -> bool:
    """确保这个会话停在登录页，返回「是否真的导航过」。

    只在页面确实不在站内时才导航：用户可能已经登录、正在自己的页面上点，
    没必要每隔几秒就把标签页拽回登录页。
    需要它的场景是：项目连上的那个标签还停在 ``about:blank``（浏览器刚起来、
    起始地址还没落地），这时候不导航的话，页面里的 ``fetch`` 根本读不到饼干。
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
    """启动浏览器并等它就绪，返回一个可以用 ``with`` 收尾的句柄。"""
    return LoginBrowser(info, profile, proxy, timeout).start()


# ---------------------------------------------------------------- 协议层
#
# 帧协议与 CDP 会话都在 ``xdao/cdp.py`` 里：浏览器登录与 PDF 渲染共用同一条通道，
# 这一层不再留在本模块。下面这组名字是**兼容出口**：本模块的既有调用方
# （界面层、测试、实际运行环境脚本）一直按这些名字引用，保留别名就不用全体改一遍。
# 这些名字在本模块里确实「定义了不用」——它们就是出口本身。pyflakes 会一直
# 报 ``imported but unused``，是知道的：别照着提示删，删了界面层与测试当场断。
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

# ``BrowserLoginError`` 是历史名字（报错文案没变，类也确实是同一个），
# 放在这里是因为它要等 cdp 的名字导入进来才能绑定。
BrowserLoginError = CdpError


# 站点地址前缀交给会话：``connect()`` 靠它挑对页面标签，
# 这样 cdp.py 自己不必知道业务站点是哪个。
SITE_URLS = (COOKIE_SITE, LOGIN_URL)


def _new_session(
    ws_url: str, timeout: float = 15.0, failure_hint: Callable[[], str] | None = None
) -> CDPSession:
    """建一条会话：带上「本站点」前缀，并让会话用本模块的 ``_http_json`` 读标签列表。

    两个名字都在**调用时**从本模块的名字表里取：
    * ``CDPSession`` —— 调用方（界面测试）会替换本模块的 ``CDPSession`` 来塞替身，
      必须取替换后的那个，不能是导入时就绑死的类对象；
    * ``_http_json`` —— 老代码里读 ``/json/list`` 就发生在本模块，把「怎么读」
      显式交给会话，替换这个名字才仍然换得掉会话的行为。

    ``failure_hint`` 一路交给会话：读调试接口会在预算内重试，重试期间用它问
    「浏览器进程还在吗」——不在了就当场报死因，别让用户干等（见
    :meth:`LoginBrowser.devtools_failure_hint`）。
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
    """挑一个页面标签：优先本站点，其次任意非内部页，最后兜底第一个。"""
    from .cdp import pick_page, pick_site_page

    site = pick_site_page(pages, list(SITE_URLS))
    return site if site is not None else pick_page(pages)


def _pick_site_page(pages: list[dict]) -> dict | None:
    """挑出属于本站点的标签；没有就返回 None。"""
    from .cdp import pick_site_page

    return pick_site_page(pages, list(SITE_URLS))


# ---------------------------------------------------------------- 饼干


#: 「这明显是一句话，不是一个值」：中日韩文字与全角标点。
#:
#: 站点把人话（「没权限访问」之类）塞进正文时，粗筛得能挡住；除此之外一律放行。
_LOOKS_LIKE_PROSE = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")


def looks_like_userhash(value: str) -> bool:
    """像不像一个 userhash：非空、至少 6 位、无空白、无 ``;``、不成句中文。

    X 岛的 userhash 是 8 位左右的不透明串。这里是给「用户粘贴了一堆东西」和
    「站点正文里抠出来的值」兜底用的粗筛，不要求它懂 X 岛的内部规则 ——
    真假由 :func:`xdao.gui.verify_userhash_live` 去问服务端。

    2026-10-02（v0.13.25）放宽：以前要求**全是可打印 ASCII**。实际运行中站点从导出页
    回给项目的值只要含一个非 ASCII 字符（正文里的字节被解码成替换字符，或高位字节），
    这里就判「不像」；而调用方当时是**一声不响**地丢掉，界面上只剩「还没有 userhash」。
    复现结果正是这样：用户自己在站点里看饼干列表一切正常，程序却一个字都不说。
    现在只挡一眼就不是值的东西（空白、``;``、尖括号、成句的中文）。
    """
    if not value or len(value) < 6:
        return False
    if ";" in value or "<" in value or ">" in value:
        return False
    # 空白要显式挡：``str.isprintable()`` 认为空格是可打印的，只靠它会把
    # 「ABC 12345」这种两句拼在一起的东西当成一个值。
    if any(character.isspace() for character in value):
        return False
    if _LOOKS_LIKE_PROSE.search(value):
        return False
    return any(character.isprintable() for character in value)


def _bare_candidate(token: str) -> str | None:
    """把一小段文本当成「只是一个值」去认：去掉成对引号后再粗筛。

    带 ``=`` 的片段一律不认：那说明这是 ``名字=值`` 的残留（比如用户只复制了
    ``userhash=`` 这半行），而值本身就带等号的情况由上面那条 ``userhash=``
    正则负责——那条路径才是「用户明确贴了前缀」的证据。
    """
    candidate = token.strip().strip("\"'").strip()
    if "=" in candidate:
        return None
    if not _BARE_VALUE_RE.match(candidate):
        return None
    return candidate if looks_like_userhash(candidate) else None


def parse_userhash_input(text: str) -> str | None:
    """从用户粘贴的内容里抠出 userhash，抠不到返回 None。

    用户会贴进来的东西五花八门：整段 Cookie 串、``userhash=…`` 一行、
    导出接口返回的 JSON、以及只把值本身复制过来（有时带引号或换行）。
    按「越像整段粘贴的越先试」的顺序依次尝试。
    """
    if not text or not text.strip():
        return None
    # 值两侧可能带引号（"userhash=\"…\""），引号本身不能算进值里。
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
    # 从开发者工具的 cookie 表格里复制时会带上 "userhash" 这一行标题：
    # 这时整段里只有唯一一个像值的片段。
    values = [
        token
        for piece in re.split(r"[\s,;]+", text.strip())
        if (token := _bare_candidate(piece)) is not None
        and piece.strip().strip("\"'").lower() not in {"userhash", "cookie"}
    ]
    if len(values) == 1:
        return values[0]
    return None


# 「应用一块饼干」这一段全部走**导航**，不在页面里复刻接口。
#
# 无法直接通过 fetch 复现此流程（v0.13.15 的做法，实际运行环境失败）：站点自己的「应用」是
# 跳转式的 —— 点下去先落到站点自己的「跳转提示」页（1496 字节、<title>跳转提示</title>、
# <a id="href" href="…">），再由那一页跳到真正的落地页，userhash 是在落地那一跳里
# 由主站种下的。页面里 fetch 拿回来的只是那张提示页的 HTML：它既不执行提示页里的
# meta refresh、也不会发出第二跳，饼干罐里始终没有 userhash —— 用户明明登录好了，
# 界面却一路等到超时（复现时的截图）。
# 导航走的是浏览器自己的路：跳转页自己会跳，饼干也就种上了。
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

# 跟着站点自己的「跳转提示」页最多跳几次：列表 → switchTo → 落地页，两次就够，
# 上限只是防站点把跳转写成一圈。
MAX_COOKIE_JUMPS = 3
# 站点自己的「跳转提示 / 倒计时」页要等多久（v0.13.21）。实际运行环境那一页上写着
# 「等待时间：1」，可那是站点自己的 JS 在倒数，慢一点的机器、慢一点的网都会拖几秒；
# 等不到就等不到，别把用户的一页停在那儿不管。
JUMP_WAIT_SECONDS = 8.0
# 应用之后等饼干罐里出现 userhash 等多久、隔多久看一眼（v0.13.21）：
# 种 userhash 的是站点自己那一跳的响应，读早半拍罐里就是空的。
COOKIE_WAIT_SECONDS = 4.0
COOKIE_WAIT_POLL = 0.5
# 一次导航最多等多久。等的是 ``document.readyState == 'complete'``：跳转提示页
# 要在文档加载完之后才跳，早一瞬去读，读到的还是那张提示页。
NAVIGATE_TIMEOUT = 10.0
# 导航期间轮询页面状态的间隔。
NAVIGATE_POLL = 0.25


def _cookie_action_base() -> str:
    """``switchTo`` / ``export`` 两个接口所在的目录，从常量推出来免得写两遍。"""
    prefix = COOKIE_LIST_PATH.rsplit("/", 1)[0]
    return f"{COOKIE_SITE}{prefix}/"


def build_find_apply_script() -> str:
    """返回「看看当前页有什么」的脚本（只读 DOM，不发请求）。

    返回值里有：当前地址、是否登录页、跳转提示页的目标、列表里「应用」链接
    指向哪、认出来的 id 有哪些、表格行数与链接数（后两个是给诊断用的）。
    """
    return _FIND_APPLY_JS.replace("__COOKIE_BASE__", json.dumps(_cookie_action_base()))


@dataclass(frozen=True)
class LeafCookie:
    """领饼干的结果：成功给值，失败给一句能直接写进窗口的话。

    保留 ``detail`` 信息的原因是：这条路以前是**静默**的（异常一律吞掉、返回 None），
    实际运行中表现为「登录好了，程序一直等到超时」，用户截的图里没有任何线索。
    ``navigated`` 表示这一次去动过用户的页面（导航过，或者读页面状态时就出错了）：
    界面层拿它决定下一次重试要不要缓一缓 —— 连着几秒把标签页弹来弹去，比多等一会儿糟。
    """

    value: str | None = None
    detail: str = ""
    navigated: bool = False


def cookie_urls_for(session: "CDPSession") -> list[str]:
    """读饼干时该问哪些地址。

    ``Network.getCookies`` 只回「会发给这些地址」的饼干，所以不能只问一个：
    站点可能在 ``www`` 之外的域上种 userhash，也可能带路径限定；当前页面地址也
    一起问上，免得漏掉只对那一页可见的那块。
    """
    urls = [f"{COOKIE_SITE}/", f"{COOKIE_SITE}{COOKIE_LIST_PATH}", "https://nmbxd1.com/"]
    try:
        current = (session.current_url() or "").strip()
    except Exception:  # noqa: BLE001 —— 读不到地址不该让整件事失败
        current = ""
    if current.startswith("http") and current not in urls:
        urls.append(current)
    return urls


def userhash_from_cookies(cookies: Iterable[dict]) -> str | None:
    """从饼干列表里挑 userhash：认值的形状，域只要沾 ``nmbxd1`` 就算。"""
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
    """读一次饼干罐（不问服务端）。读不到或读失败都只是 ``None``。"""
    try:
        cookies = read_site_cookies(session, urls)
    except Exception:  # noqa: BLE001 —— 这里只回答「罐里有没有」
        return None
    return userhash_from_cookies(cookies)


def _probe_http_json(url: str, timeout: float = 5.0) -> object:
    """读一次调试接口，**不重试** —— 多扇窗挑一扇时的「问一句就走」。

    此处不直接使用会话默认的 ``_http_json``：它带着 ``cdp._DEVTOOLS_READ_BUDGET``
    （8 秒）的预算，那是留给「端口文件刚写出来、调试服务还没开始收连接」的时差的。
    挑窗时那扇窗的端口刚被 :func:`_profile_in_use` 验过是活的（用的是同一个不重试的
    读法），真读不通就不必替它等满预算 —— 否则「哪扇窗登录过」这一个问题能把开窗
    拖慢十几秒。
    """
    from .cdp import _http_json_once

    return _http_json_once(url, timeout)


def window_userhash(ws_url: str, timeout: float = WINDOW_PROBE_TIMEOUT) -> str:
    """问一扇**已经开着的**窗口：「你罐里有没有 userhash」（v0.13.38）。

    实际运行中：世界上有过两扇程序窗，用户在 A 窗里登录着（罐里有 userhash），
    程序却接上了 B 窗（空罐）—— 于是「F12 里有饼干、程序说没有」，怎么点「应用」
    都对不上。两扇窗谁先开的、谁最新，跟「谁登录过」没有半点关系，能回答这个问题
    的只有罐本身。这里只跟那扇窗的调试端口说两句话：连上去、读一次饼干、断开；
    不导航、不点按钮、不看页面，用户正停着的那一页连闪都不会闪。

    读不到（连不上、罐是空的、超了预算）一律回空串，调用方按「这扇没有登录痕迹」处理。
    """
    names = globals()
    try:
        session = names["CDPSession"](
            ws_url,
            timeout=timeout,
            site_urls=list(SITE_URLS),
            http_json=_probe_http_json,
        )
    except Exception:  # noqa: BLE001 —— 连会话都建不起来，就当这扇问不出来
        return ""
    try:
        session.connect()
    except Exception:  # noqa: BLE001 —— 连不上、或者它一个页面标签都没有
        return ""
    try:
        return read_userhash_cookie(session) or ""
    except Exception:  # noqa: BLE001 —— 读的过程中那扇窗退了
        return ""
    finally:
        try:
            session.close()
        except Exception:  # noqa: BLE001 —— 关连接失败不值得往上抛
            pass


def _open_window_session(
    ws_url: str, timeout: float, *, browser_level: bool = False
) -> "CDPSession | None":
    """连上一扇**已经开着的**窗口；连不上回 ``None``（调用方按「问不出来」处理）。

    抽出来是因为 v0.13.45 起这同一手要连两次（问有没有登录痕迹、读整罐），
    超时、替身与关连接的写法必须完全一致。

    ``browser_level=True``（v0.13.47）表示「**就要挂在浏览器端点本身上**」：会话默认
    会把 ``/devtools/browser/…`` 换成某个页面标签，而 ``Target.getBrowserContexts``
    与「按上下文读饼干」只认浏览器端点。这条开关只有问「同一只浏览器里的别的罐」时用。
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
    except Exception:  # noqa: BLE001 —— 连会话都建不起来，就当这扇问不出来
        return None
    try:
        session.connect()
    except Exception:  # noqa: BLE001 —— 连不上、或者它一个页面标签都没有
        return None
    return session


def _close_window_session(session: "CDPSession") -> None:
    """关掉问完的那扇连接；关连接失败不值得往上抛。"""
    try:
        session.close()
    except Exception:  # noqa: BLE001
        pass


def window_jar(ws_url: str, timeout: float = WINDOW_PROBE_TIMEOUT) -> list[dict]:
    """读一扇**已经开着的**窗口的整罐，只留域沾 ``nmbxd`` 的（v0.13.45）。

    跟 :func:`window_userhash` 是同一手：连上去、读一次、断开；不导航、不点按钮，
    用户正停着的那一页连闪都不会闪。读不到（连不上、超预算、那扇刚好退了）一律
    回空表 —— 调用方按「这一扇里没有」处理。
    """
    session = _open_window_session(ws_url, timeout)
    if session is None:
        return []
    try:
        raw = session.read_all_cookies()
    except Exception:  # noqa: BLE001 —— 读的过程中那扇窗退了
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
    """把**每一扇活着的程序窗**都问一遍：目录名、端口、那一罐里有哪些饼干（v0.13.45）。

    原因（复现时的定案）：同一时刻世界上可能不止一扇程序窗 —— 程序此刻接的
    那一扇罐里只有匿名会话号，用户登录的那一扇罐里有 userhash，两扇窗的 F12 长得
    一模一样。此前对账行只报「程序接的那一扇」看见了什么，于是「F12 里有三条、
    程序只报两条」从日志里永远分辨不出：是同一只罐读漏了，还是本来就两只罐。
    这里挨个端口问一次，名单并排进对账行的 ``逐窗=`` 段 —— 两只罐的现场一张截图定案。

    ``skip_port`` 那扇跳过（调用方自己刚读过，别问第二遍）。普查本身出问题就回空表。
    """
    found: list[tuple[str, int, list[dict]]] = []
    try:
        candidates = live_browser_dirs(profile)
    except Exception:  # noqa: BLE001 —— 普查出问题不该带崩对账
        return found
    for candidate in candidates:
        try:
            port, ws_path = _parse_devtools_file(
                (candidate / "DevToolsActivePort").read_text(
                    encoding="utf-8", errors="replace"
                )
            )
        except (OSError, CdpError):  # pragma: no cover —— 探测和读之间它退了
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
    """挨个问每一扇活着的程序窗「你罐里有没有 userhash」（v0.13.45）。

    返回 ``(认出来的第一块 userhash 或空串, 每扇窗一句话的名单)``；名单的形如
    ``端口64231 browser-profile：PHPSESSID``，认出来那一扇会带上「← userhash 在这一扇」。
    第一块认出来的饼干值交给界面层照常走 ``verify_userhash_live`` 验一遍 ——
    饼干在别人的罐里不等于它还有效。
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
    """给的地址是否**浏览器端点**本身（``…/devtools/browser/<id>``）。"""
    return "/devtools/browser" in str(url or "")


def _browser_endpoint(ws_url: str, timeout: float) -> str:
    """把「随便哪个调试地址」换成**浏览器端点**（v0.13.47）。

    该步骤的设计依据是：界面层手里那个 ``browser_ws_url`` 实际运行中常常是**页面**地址
    （``DevToolsActivePort`` 第二行给的就是页面的调试路径，见
    :meth:`LoginBrowser.start`），而 ``Target.*`` 与「按浏览器上下文读饼干」只认
    浏览器端点。这里拿地址里的主机端口去问一句 ``/json/version``，把它的
    ``webSocketDebuggerUrl`` 拿回来；本来就已经是浏览器端点就直接用；问不到回空串
    （调用方按「这一问问不出来」处理）。
    """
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
    except Exception:  # noqa: BLE001 —— 端口不答话就是「问不出来」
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
    """从**浏览器级**端点把每一份罐都读一遍（v0.13.47）。

    还需要验证：``v0.13.45`` 的 ``逐窗=`` 问的是**别的浏览器进程**（别的
    端口），可复现时的形状是「**同一扇**挂着程序横条的窗、同一个端口，
    F12 里明明白白有 userhash，程序四条读法一条都没看见」。同一只浏览器内部还能
    分出好几份罐 —— cookie 是按 ``BrowserContext`` 分开存的（无痕窗、Edge 的
    「工作区」那种各一份，互相看不见）。页面级连接只能看见自己那一份，浏览器级
    才问得到别人的：这里先读默认那份，再按 :meth:`CDPSession.browser_context_ids`
    把每一份额外的罐都读一遍。

    返回 ``[(标签, 饼干表)]``，标签形如 ``默认`` / ``上下文3f2a1b``；连不上浏览器级
    端点就回空表（调用方按「问不出来」处理）。读某一份失败只跳过那一份。

    给的地址不必是浏览器端点：界面层手里那个 ``browser_ws_url`` 实际运行中常常是**页面**
    地址，这里先用 :func:`_browser_endpoint` 换成浏览器端点（本来就是的就直接用）。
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
        except Exception:  # noqa: BLE001 —— 默认那份读不到就往下问问别的
            pass
        try:
            contexts = session.browser_context_ids()
        except Exception:  # noqa: BLE001 —— 问不到上下文名单（老浏览器/页面级连接）
            contexts = []
        for context_id in contexts:
            try:
                cookies = session.read_storage_cookies(context_id)
            except Exception:  # noqa: BLE001 —— 那一份刚好没了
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
    """同一只浏览器里有哪些**页面标签**、各在哪份罐里（v0.13.48）。

    独立查询页面目标的依据是：``页=`` 只数得出「几扇」（那一手读的是 HTTP ``/json/list``），
    数不出「每扇挂在哪个浏览器上下文里」。复现时的形状正是「程序读的那扇
    （login.html、罐里只有 PHPSESSID）和用户眼前那扇（已登录的 index.html）对不上，
    而且 ``页=1``」—— 页面**各有几份罐**这件事只有浏览器的 ``Target.getTargets``
    答得出来（``Target.getBrowserContexts`` 连无痕窗都不列，见
    :meth:`CDPSession.browser_context_ids`）。

    返回 ``[{"url": …, "context": …, "targetId": …, "ws": …}]``；给的地址不必是浏览器
    端点（:func:`_browser_endpoint` 会换）。问不出来回空表，绝不往外抛。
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
        except Exception:  # noqa: BLE001 —— 问不出来就当「这一手没跑」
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
    """把 :func:`browser_page_targets` 的结果写成对账行 ``窗口=`` 那一段的一句句（v0.13.48）。

    每条形如 ``第1扇（默认）https://…`` / ``第2扇（上下文3f2a1b）https://…``：地址截 60 字，
    上下文只写前 6 位（和 ``别路=`` 的叫法一致，对得上号）。地址不是秘密，可以进日志。
    """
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
    """一份罐里有哪些名字（v0.13.51）：复用 :func:`summarize_cookies`，另标出分区那类。

    分区饼干（CHIPS）在实际运行中常常正是「F12 看得见、按地址读看不见」的那一块，所以
    单独用一句话点出来；值一个都不写。
    """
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
    """把「这一刻浏览器里每一份罐各有哪些名字」写成一行（v0.13.51）。

    复现时的死结是：同一扇窗、F12 里那块 70 字节的 userhash 明明白白，
    程序四条读法一条也没看见，而「读罐对账」只在某一轮里写一行 —— 登录落在哪一秒、
    落在哪一份罐里，日志上断不出前后。这一行每隔十几秒写一次（罐没变就不重复写），
    于是「饼干罐是随登录一起长的，还是程序盯错了另一份罐」一对就清楚。

    形状：``默认=PHPSESSID、memberUserspapapa｜上下文2c8811=PHPSESSID｜页=第1扇（上下文2c8811）https://…``
    （``页=`` 那半段复用 :func:`describe_page_targets`）。任何一步问不出来就少写一段，
    整条问不出来回空串，绝不往外抛。
    """
    if not browser_ws_url:
        return ""
    try:
        jars = browser_level_jars(browser_ws_url, timeout=timeout)
    except Exception:  # noqa: BLE001 —— 这一手只是证据，不许拦下登录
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
    """同一只浏览器里，别的「罐」（浏览器上下文）里有没有 userhash（v0.13.47）。

    返回 ``(认出来的第一块 userhash 或空串, 名单)``。名单**只写默认那份之外的罐**
    —— 默认那份调用方自己刚读过，重复一遍只是噪音；一份额外的罐都没有，名单就是空的
    （``别路=`` 段不出现）。名单形如
    ``上下文3f2a1b：PHPSESSID、userhash（userhash 在这一份里）``。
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


def jar_dump(
    session: "CDPSession",
    *,
    page_urls: list[str] | None = None,
    browser_ws_url: str = "",
    profile_path: str = "",
    timeout: float = WINDOW_PROBE_TIMEOUT,
) -> dict:
    """把「这一刻程序实际读到了什么」原样抄成一份可以拿去比对的数据（v0.13.47）。

    增加该处理步骤的原因是：复现时，同一扇窗、同一个端口，F12 有
    ``userhash``、程序四条读法全无。日志里只有**名字**，对不出「域、路径、分区键、
    哪一份罐、哪条读法」实际差在哪 —— 名字一样的两块饼干可以分属不同上下文，
    F12 那份和程序那份都可能各自成立。这里把每条读法的**原始返回**（含域、路径、
    ``partitionKey``、``browserContextId`` 等全部字段）都抄下来，读不出来的字段写
    出错原因，然后由 :func:`write_jar_dump` 落盘。

    v0.13.48 多抄两样（复现时的怀疑：程序读的那扇页面 ≠ 用户眼前那扇，而
    目录名又分不出「常驻罐」还是「一次性罐」）：

    * ``罐路径``（``profile_path``）：这次真正在用的资料目录**完整路径**；
    * ``目标``：浏览器里每个目标的原始 ``targetInfos``（含 ``type`` / ``url`` /
      ``browserContextId``）—— 「同一扇窗、两份罐、各自读得到什么」逐字段对账要靠它。

    里面**有饼干值**（会话凭据），只写在临时目录、只在等超时那一刻写一次，
    内容仅用于诊断；函数本身只组装数据，不落盘。
    """
    dump: dict[str, object] = {
        "时间": time.strftime("%Y-%m-%d %H:%M:%S"),
        "页面地址": [],
        "按地址读": None,
        "整罐读": None,
        "页面JS": None,
        "浏览器级": [],
        "罐路径": str(profile_path or ""),
        "目标": [],
    }
    urls = list(page_urls or [])
    try:
        dump["按地址读"] = session.read_cookies(urls) if urls else None
    except Exception as exc:  # noqa: BLE001 —— 这条读挂了要写下来，不能吞
        dump["按地址读"] = f"出错（{type(exc).__name__}）：{exc}"
    try:
        dump["整罐读"] = session.read_all_cookies()
    except Exception as exc:  # noqa: BLE001
        dump["整罐读"] = f"出错（{type(exc).__name__}）：{exc}"
    try:
        dump["页面JS"] = session.evaluate("document.cookie")
        dump["页面地址"] = [session.evaluate("location.href")]
    except Exception as exc:  # noqa: BLE001
        dump["页面JS"] = f"出错（{type(exc).__name__}）：{exc}"
    rows: list[dict] = []
    for label, jar in browser_level_jars(browser_ws_url, timeout=timeout):
        rows.append({"罐": label, "饼干": jar})
    dump["浏览器级"] = rows
    # v0.13.48：浏览器里每个目标的原始信息（含 browserContextId）—— 「页=1 却有两扇
    # 窗」这种矛盾，只有把目标表原样抄下来才定得了案（见 browser_page_targets）。
    targets: list[dict] = []
    for row in browser_page_targets(browser_ws_url, timeout=timeout):
        targets.append(
            {
                "地址": row.get("url", ""),
                "上下文": row.get("context", ""),
                "目标": row.get("targetId", ""),
            }
        )
    dump["目标"] = targets
    return dump


def write_jar_dump(data: dict, *, stamp: str) -> Path:
    """把 :func:`jar_dump` 的数据写进 ``%TEMP%``，返回落盘路径（v0.13.47）。

    写在临时目录里、文件名带窗口号（``xdao-读罐详单-<窗口号>.json``）：诊断完就能删，
    也不会混进用户的文档目录。写不进去不值得误事 —— 调用方自己吞异常。

    人话：这份文件**有饼干值**。它只写在本机 ``%TEMP%``、只在等超时那一刻写一次，
    用途是让「程序读到的」和「F12 里看到的」能逐字段对上；贴给别人之前请自己掂量，
    用户看着实在没法自己解决时再贴。
    """
    safe = "".join(ch for ch in str(stamp or "no-stamp") if ch.isalnum() or ch in "-_")
    path = Path(tempfile.gettempdir()) / f"xdao-读罐详单-{safe or 'no-stamp'}.json"
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    return path


def _page_state(session: "CDPSession") -> dict:
    """读当前页面的状态；读不到就给空字典（调用方按「认不出来」处理）。"""
    raw = session.evaluate(build_find_apply_script())
    try:
        state = json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001 —— 浏览器回了意料之外的东西
        return {}
    return state if isinstance(state, dict) else {}


def _navigate(session: "CDPSession", url: str) -> str:
    """导航到 ``url`` 并等页面加载完，返回落地后的地址。

    导航期间 ``Runtime.evaluate`` 会因为「换了文档」而失败，这是正常的，接着
    轮询就是 —— 真正要等的是 ``readyState == 'complete'``。
    """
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
    """等站点自己的「跳转提示」页跳完，并跟着跳（最多 :data:`MAX_COOKIE_JUMPS` 跳）。

    v0.13.21 之前这里是**一次性读**：读的那一刻页面上没有 ``a#href``/meta refresh 就
    什么都不做。实际运行中正好踩中 —— 导航到 ``switchTo`` 之后站点回的是它自己的倒计时页
    （「饼干切换成功!」+「页面自动跳转 等待时间：1」），那一刻页面上确实两个都没有，
    于是这一跳被跳过，调用方紧接着把标签页拖去导出页，站点自己的第二跳就再也没发生，
    userhash 永远种不上（复现现象）。

    现在分两种「还得等」的情况：页面上已经写好了目标（``jump``）就直接跟过去；只写着
    「等待时间」就**等它自己跳**，每 :data:`NAVIGATE_POLL` 秒重读一次页面状态，跳完
    （不再是跳转/倒计时页）或超过 ``budget`` 秒才收手。

    ``budget`` 缺省取 :data:`JUMP_WAIT_SECONDS`（**取在调用时**，用例把那个常量改小
    才拦得住这条路上的等待）。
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
            continue  # 站点正在跳的时候读页面状态失败很正常，接着等
        if fresh:
            state = fresh
    return state, hops


def _wait_for_cookie(
    session: "CDPSession", urls: list[str] | None = None, *, budget: float | None = None
) -> str | None:
    """应用之后**等**饼干罐里出现 userhash（v0.13.21），不是只读一次。

    站点是在跳转落地那一跳的响应里把 userhash 种进饼干罐的，读早半拍就是空；以前这里
    只读一次，读空就判「应用了饼干，但浏览器里始终没出现 userhash」，然后去导出一趟 ——
    正好把还在跳的标签页拽走，越试越不成功（复现现象是这么卡住的）。

    ``budget`` 缺省取 :data:`COOKIE_WAIT_SECONDS`（取在调用时，方便用例调小）。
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
    """页面上的可见文字（导出页可能把值直接印在页面上）。"""
    try:
        return session.evaluate("document.body ? document.body.innerText : ''") or ""
    except CdpError:
        return ""


def userhash_from_export_text(text: str) -> str | None:
    """导出接口的三种返回形态（照 ``client._extract_userhash_from_export`` 写）。"""
    body = (text or "").strip()
    if not body:
        return None
    try:
        data = json.loads(body)
    except Exception:  # noqa: BLE001 —— 不是 JSON 就往下走文本匹配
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
    """登录之后去站点的「饼干」页领一块饼干，返回 :class:`LeafCookie`。

    每一步都可能没成，没成时带着一句人话回来（界面层把它挂在窗口上）：

      1. 还在登录页 → 只说「还没登录」，**绝不导航**：用户可能正在输验证码，
         把他从表单上拽走比多等一会儿糟得多；
      2. 当前页是站点自己的「跳转提示」页 → 等它跳完并跟着跳；
      3. 当前页不是「饼干」列表 → 导航到列表页（再跟着跳）；
      4. 列表里取最后一块（最新申领的权限最全）→ 导航到它的 ``switchTo`` 地址，
         这一步会让主站把 userhash 种进浏览器；
      5. 等饼干罐里出现 userhash；还是没有，就再导航一次导出页，从页面文字里找一遍。

    ``navigate=False`` 时**只读页面状态和饼干罐**，一个标签页都不碰（v0.13.23 起界面层
    固定走这一支）：站点那边「应用」是跳转式的，程序一导航，用户的标签页就会被留在
    站点自己的「饼干切换成功!」倒计时页上原地重载 —— 用户看到的就是「一直无限跳转」
    （复现现象）。领饼干的正事交给 :func:`apply_leaf_cookie_over_http`
    （走 HTTP，见 ``XdaoClient.apply_cookie``）。

    ``waiting_for_login=False``（界面层在**已经真去应用过**之后传，v0.13.21）表示
    「页面停在登录页」不再按「用户正在打字」处理：程序自己那一趟导出页导航会把还没种上
    userhash 的标签页弹到登录页，要是照旧早退，就再也不会去应用饼干，界面上只会每隔
    几秒重复一句「这个窗口里还没登录（页面停在登录页）」直到超时（复现现象 卡住的
    正是这一支）。这时宁可继续去「饼干」页试，也要把真实结果报回来。
    """
    try:
        if not navigate:
            value = read_userhash_cookie(session, urls)
            if value:
                return LeafCookie(value, "")
            # 不导航，但**要看一眼页面**（v0.13.23）：用户还在登录页打字时，界面层得
            # 如实说「还没登录」，而不是一句笼统的「试过了」——那种话在实际运行中跟卡死
            # 没区别（v0.13.17 的教训）。看一眼不算打扰：只读 DOM，不动标签页。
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
                # v0.13.36 补后半句（实际运行时复现）：这一支正是「页面不是登录页、罐里却
                # 没有 userhash」——用户看到的多半是上次登录留下的「饼干列表」缓存画面，
                # 得说破，否则他会以为已经登进去了、剩下的是程序的锅。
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
            # 实际运行中走到的就是这一支（匿名开「饼干」页 → 站点把页面跳到登录页）：
            # `navigated` 必须按真跳没跳报，界面层拿它决定下次重试要不要缓一缓。
            # 已经真去应用过之后（waiting_for_login=False）不再从这里返回：那多半是
            # 程序自己那一趟导出页导航把标签页弹回来的，停在这里就再也领不到饼干了。
            return LeafCookie(
                None, "跟着站点的跳转回到了登录页 —— 这个窗口里的登录没成。", hops > 0
            )
        if not state.get("ids") and COOKIE_LIST_PATH not in str(state.get("url") or ""):
            # 用户停在论坛/用户首页都很正常：那些页面的 DOM 里没有列表，
            # 自己去「饼干」页要一份（导航，不是 fetch）。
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
        # 等它种上（v0.13.21）：站点是在上面那一跳的**落地响应**里种 userhash 的，
        # 读早半拍罐里就是空的 —— 以前读空就往下走去导出了。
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
    """只要值的老签名；要诊断就调 :func:`fetch_leaf_cookie`（界面层走那条）。"""
    return fetch_leaf_cookie(session).value


def named_userhash_entries(cookies: Iterable[dict]) -> list[dict]:
    """罐里所有叫 userhash、域沾 ``nmbxd1`` 的饼干（v0.13.29，诊断用）。

    与 :func:`userhash_from_cookies` 的差别只在**不认值的形状**：名字和域对上了就收。
    界面层拿它区分「罐里根本没有」和「有但值长得不对」—— 后一句以前只能写成
    「还没有 userhash」，跟真没有一模一样，界面截图里查无可查。
    """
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
    """把浏览器里属于本站点的饼干**整罐**读出来（不只是 userhash，v0.13.22）。

    界面层拿它去走 HTTP 那条熟路（:func:`apply_leaf_cookie_over_http`）：浏览器只负责
    让用户把验证码认过去，剩下的协议交给 ``XdaoClient``。

    v0.13.29 起这罐是**两读合并**：先按地址过滤的 ``Network.getCookies``，再补一次
    不问地址的整罐读（:meth:`CDPSession.read_all_cookies`），只留域沾 ``nmbxd`` 的、
    按（名字、域、路径）去重。起因是实际运行中 ``getCookies`` 会系统性漏掉存储里明明白白
    存在的 userhash（2026-10-02 的四张截图：对话框名单里从头到尾没有 userhash，同
    一个浏览器的 F12 Application 面板里却一直有），过滤维度定位不出来，那就干脆把
    不过滤的那一读也问一遍。整罐读失败不拖累主路，只用按地址那一读的结果。

    v0.13.42 起整罐那一读本身是 ``Network.getAllCookies`` 与 ``Storage.getCookies``
    的并集（:meth:`CDPSession.read_all_cookies`）：F12「应用程序 → Cookie」面板读的
    是 ``Storage`` 那一族，两条路各问一次、谁的名单更全用谁的 —— 实际运行中 里
    「F12 有 ``userhash``、四读合并却说没有」就是这种「某一条读法漏了」的形状
    （v0.13.44 实际环境验证后改准：运行环境 Edge 上 ``Network.getAllCookies`` 也读得到分区
    饼干，并集留着的理由是「不赌浏览器版本」，不是「另一条一定瞎」）。

    按地址那一读读不到就**抛**（v0.13.23）：以前这里把异常吞成空列表，界面层于是把
    「读不出来」和「罐里没登录」当成同一件事 —— 实际运行中表现为 HTTP 那条路一声不响地
    被跳过，界面截图里只剩 CDP 那句「还没登录」，查无可查（复现现象）。现在调用方会把
    这句话原样说出来。
    """
    cookies = session.read_cookies(list(urls) if urls else cookie_urls_for(session))
    merged = [item for item in (cookies or []) if isinstance(item, dict)]
    seen = {
        (str(item.get("name")), str(item.get("domain")), str(item.get("path")))
        for item in merged
    }
    try:
        whole = session.read_all_cookies()
    except Exception:  # noqa: BLE001 —— 兜底路失败不该把主路也噤声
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
    # v0.13.34 第四读：页面自己的 document.cookie（F12 同源视角）。实际运行时复现：
    # 用户的 F12 面板里 userhash 明明躺着，程序三条 CDP 读法却都看不见 —— 探针
    # （_scratch/probe_jar_read_v1334.py）证明管道对任何 flag 组合都读得到，剩下的
    # 偏差只能出在「CDP 问的存储上下文 ≠ 页面所在的上下文」。页面 JS 看见的就是
    # 用户看见的，这一读直接把那个视角接进合并罐；HttpOnly 的饼干它看不见，所以
    # 只当补充源，不作废前三读。全程可失败：读不到就当没有，绝不打扰主路。
    for item in read_page_document_cookies(session):
        key = (str(item.get("name")), str(item.get("domain")), str(item.get("path")))
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return merged


def parse_document_cookie(text: str, host: str) -> list[dict]:
    """把 ``document.cookie`` 那串拆成和 CDP 读同形的条目（v0.13.34）。

    只拆「名=值」；值里允许再出现 ``=``（按第一个等号切）。域记成当前页的 host、
    路径记成 ``/`` —— JS 本来就不暴露这两样，这样合并去重时能对上 CDP 条目的键。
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
    """读被盯页面自己的 ``document.cookie``（v0.13.34）。

    只在页面确实站在 X 岛站内时才读（别的域的 JS 罐与本程序无关），并且**一切
    异常都咽掉回空列表**：这是第四视角的补充源，它出任何问题都不许影响前三读。
    """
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
    """在页面自己的本地存储里找一块像 userhash 的值（v0.13.51）。

    复现时的形状是「同一扇窗、F12 的 Cookie 列表里 70 字节的 userhash 明明
    在那里，程序四条读法一条也没看见」。饼干罐既然排除了分区那条路（探针
    ``probe_chips_response.py``：真 CHIPS 饼干四条读法都看得见），还有一种可能：
    站点把登录态**同时**写进了 ``localStorage``/``sessionStorage``，或者只写在那里。
    这一手就是把那两个存储扫一遍。

    只做**粗筛**（:func:`looks_like_userhash`），认下来的值照样要过服务端那一关
    （界面层拿到后走 ``verify_userhash_live``），所以宁松勿严。任何一步出问题回空串。
    """
    try:
        raw = session.evaluate(_STORAGE_SCAN_SCRIPT)
    except Exception:  # noqa: BLE001 —— 页面读不了就当没有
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
    """罐子里有哪些饼干：只报**名字**（值一律不写，日志要能直接贴给人看）。

    给界面层报诊断用（v0.13.23）：实际运行中「读不到饼干」和「只读了匿名会话号」看起来
    一模一样，把名字写进提示行和运行日志，界面截图就能说清卡在哪。
    """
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
    """「读罐对账」一行：挂着哪页、读的是哪份罐、四路各自看见哪些**名字**（v0.13.34）。

    原因：F12 看得见 userhash、程序四路合并读却报没有，而对话框
    只说合并结果 —— 分不出漏在哪一读。这一行把每一路的名单并排写进运行日志，
    下次一张截图就能定位（漏在按地址读。整罐读。还是挂错了上下文）。
    规矩与 :func:`summarize_cookies` 相同：**只报名字，值一个字符都不写** ——
    日志要能直接贴给人看，userhash 就是通行证本身。

    v0.13.35 补三段（复现时的教训：四路名单一致、却仍定不了案）：
    ``罐=`` 是这份资料目录的目录名 —— 和日志里「开窗前普查」那句对得上，就能排除
    「用户登录的窗口 ≠ 程序读的窗口」；``全罐=N`` 是**不滤域**的原始条数，用来分清
    「罐里真没有」和「被 nmbxd 过滤吃掉了」；``原始userhash=`` 直接在原始罐里按名字
    找，报它的域/路径/HttpOnly/是否分区（CHIPS 分区饼干是探针没测过的读法差异），
    照样绝不报值。``jar_tag`` 空就不写罐段。

    v0.13.36 补一段 ``页=``（复现时的僵局：可见窗口显示已登录的饼干列表页，
    可对账行里 ``挂=`` 一直是 login.html —— 一扇窗里实际是几页站点标签、程序每轮
    重挑时看见的顺序是什么，光看 ``挂=`` 定不了案）：报**此刻**浏览器里能挂上的
    页面标签条数与各自地址（每条截 60 字、最多列 4 条，地址不是秘密，可以进日志）。
    僵尸标签、双标签顺序翻转，从此一张截图就能看出来。

    v0.13.37 补一段 ``接=``（复现时的定案：饼干窗硬刷新都不弹回、程序对账
    却写 页=1 只有登录页 —— 用户和程序各看着一扇窗，两个罐永远对不上）：报程序
    此刻**接的是哪一扇**（调试端口）。端口号是 CDPSession 自己不知道的（它只知道
    WebSocket 地址），所以由调用方传：``link_tag`` 空就不写这段。

    v0.13.42 补一段 ``存储读=``（复现时的僵局：同一扇窗的 F12「应用程序 →
    Cookie」里躺着一条 ``userh…``（70 字节），对账行却写 全罐=2、原始userhash=无）。
    F12 面板读的是 ``Storage.getCookies``；此前 ``Storage`` 那条只在 ``Network`` 报错
    时才当兜底问一次，于是「两条读法名单不一致」的现场无迹可查。现在 ``整罐读=`` 与
    ``全罐=`` 报的是两条路的并集，``存储读=`` 单列 ``Storage`` 自己看见的名单 ——
    下一张截图就能分清「Storage 有、别的没有」还是「两边都没有」（后者 = 读错了罐）。
    v0.13.44 实际环境验证：并集存在的理由是两条路名单可能不一致（本机复验里按地址读就是
    会漏分区饼干），不是「``Network`` 那条一定看不见分区饼干」。

    v0.13.45 补一段 ``逐窗=``（复现时的僵局：同一扇被程序盯着、还挂着本程序
    横幅的窗口，F12 里躺着三条饼干含 70 字节的 ``userh…``，对账行却一路写
    ``全罐=1``/``合并=PHPSESSID``）。本机三版探针（分区饼干、跨标签、浏览器端点）
    已排除「读法漏了」这条路，剩下的解释只有「程序读的那一扇 ≠ 用户登录的那一扇」——
    所以这一行现在把**每一扇活着的程序窗**各报一句：端口、罐名、那一罐里的名字清单
    （``windows_tag`` 由调用方用 :func:`userhash_across_windows` 取）。同一只罐读漏了
    还是两只罐，从此一张截图分得清。

    v0.13.46 两处补强（复现时的第二张截图：``逐窗=`` 一句都没有 —— 用户和程序
    都读不出「实际是没别的窗，还是这一手没跑」）：

    * ``逐窗=`` **always 写**：一扇活窗都没有时写「没有别的活窗口」，不再靠「这段缺席」
      传达意思（缺席的含义太容易被读成「程序没查」）；
    * 新增一段 ``哑窗=``（``stale_tag``）：有 ``DevToolsActivePort`` 文件、但那个端口
      **不答话**的自家目录名（见 :func:`stale_window_dirs`）—— 那正是「另一扇窗的调试
      端口已经死了」的形状：端口普查看不见它、进程还在。空就不写这段（没有才是常态）；
    * 新增一段 ``同罐进程=``（``procs_tag``）：命令行里正拿着这个资料目录的浏览器
      进程数（见 :func:`profile_process_pids`）。多于 1 = 还有第二个实例在共用这只罐
      （目录名一样、内存罐各自独立 ⇒ CDP 读的那一只里当然没反馈现象登录挣来的饼干）。
      查不到就不写这段。

    v0.13.47 补一段 ``别路=``（复现时的死结：同一扇挂着本程序横幅、
    同一个端口的窗，F12 里 70 字节的 ``userh…`` 明明白白，程序四条读法
    （``按地址读``/``整罐读``/``存储读``/``页面JS``）从头到尾没有它；四路读法与 F12
    同源同全这一点，重复探针验证已确认）。剩下的解释只有「读的不是同一份罐」——
    Chromium 的 cookie 按 ``BrowserContext`` 分开存（无痕窗、Edge 的「工作区」各一份，
    互相看不见），而 v0.13.45 的 ``逐窗=`` 只问**别的浏览器进程**，问不到同一只浏览器里
    的别的上下文。``contexts_tag`` 由调用方用 :func:`userhash_across_contexts` 取：
    只写**默认之外**的罐（默认那份就是上面四路的读数，重复一遍只是噪音），
    一份额外的罐都没有就不写这段。

    v0.13.48 补两段（实际运行中：v0.13.47 那轮的对账行里既没有 ``别路=``
    也没有 ``同罐进程=``，而界面截图里同一扇窗的 F12 明明有三条饼干含 userhash ——
    「程序读的那一扇/那一份罐 ≠ 用户登录的那一扇/那一份罐」这个猜测还是定不了案）：

    * ``窗口=``（``pages_tag``）：同一只浏览器里**每个页面标签**的地址与所属上下文
      （由调用方用 :func:`browser_page_targets` 取）。``页=`` 只数得出「几扇」，
      数不出「各在哪份罐里」—— 用户开着无痕窗时这两件事必须并排看；
    * ``罐路径=``（``jar_path``）：这份资料目录的**完整路径**。只写目录名分不出
      「配置目录下的常驻罐」与「%TEMP% 里的一次性罐」——而实际运行中这两个名字可能
      长得一样（都叫 ``browser-profile``），文件系统里的位置才是唯一的证据。
    """
    parts: list[str] = []
    try:
        url = str(session.current_url() or "")
    except Exception as exc:  # noqa: BLE001
        url = f"<读不到（{type(exc).__name__}）>"
    parts.append(f"挂={url[:70]}")
    try:
        pages = session.list_page_targets()
    except Exception as exc:  # noqa: BLE001 —— 替身没这个读法也走这里，明说读不到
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
    """拿浏览器里的饼干，走 HTTP 那条路「应用饼干」并读出 userhash（v0.13.22）。

    此流程不再让浏览器导航至站点的跳转页（v0.13.21 的做法）：站点给 userhash 的地方是
    **导出页的响应体**（``{"cookie": "…"}``），而浏览器那条路上，导出页会被弹回登录页、
    跳转页会自己原地重载 —— 用户看到的就是「停在『饼干切换成功!』一直跳」（复现现象）。
    HTTP 这条路从 v0.6.1 起就在用（:meth:`XdaoClient.apply_cookie`）：认「跳转提示」页、
    跟着跳、相对地址补前缀、从导出页正文里抠值、读 cookie jar 兜底，全都是现成的。

    ``user_agent``（v0.13.30）：实际运行中 上这条路「登录后没能进入用户系统
    （X 岛把请求弹回了登录页）」，而同一时刻用户的浏览器里回帖是成功的 —— 会话活着，
    被弹的是**重放**：饼干罐是 Edge 建立的，嘴却是 urllib 的缺省 UA（Chrome/124），
    站点把两张嘴认成了两个人。界面层把浏览器自报的 UA（:func:`read_user_agent`）传进来，
    这一趟才像在跟自己的会话说话。留空时按缺省 UA 走（老行为）。

    ``client`` 只给用例注入用；给 None 时自己建一个 :class:`XdaoClient`（用缺省网络设置，
    登录窗口本来就不带用户设置）。失败时把服务端/网络层那句话原样放进 ``detail`` ——
    界面层会把它写进「程序试过的几步」，是界面截图里唯一的书面线索。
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
    except Exception as exc:  # noqa: BLE001 —— 网络层的意外也要变成一句人话
        return LeafCookie(None, f"走 HTTP 领饼干时出错：{exc}")
    return LeafCookie(value, "")


def read_user_agent(session: "CDPSession") -> str:
    """浏览器自报的 User-Agent（v0.13.30），读不到给空串。

    这样处理的原因是：HTTP 重放那条路（:func:`apply_leaf_cookie_over_http`）在实际运行中被弹回
    登录页，而同一时刻用户的浏览器里回帖是成功的（复现现象）—— 会话活着，被弹的是
    **重放**：饼干是 Edge 建立的，嘴是 urllib 的缺省 UA。界面层把这里读到的 UA 传进 HTTP
    重放，让它用原主的嗓音说话。读不到就空串 —— 它是辅助，不该拦住领饼干本身。
    """
    try:
        return str(session.evaluate("navigator.userAgent") or "").strip()
    except Exception:  # noqa: BLE001 —— 页面正在换文档之类：没有就算了
        return ""


def build_page_fetch_script(url: str) -> str:
    """生成「在页面里用 fetch GET 一个同源地址」的脚本（v0.13.30）。

    采用 fetch 的依据是：请求由浏览器自己发出 —— UA、头、TLS 指纹、饼干罐（含 HttpOnly/Secure）
    全是原主的，不存在 HTTP 重放那种「换一张嘴说话就被弹回登录页」的问题；而它是后台请求，
    **一个标签页都不碰**（v0.13.21 立的规矩是不动用户的页面，不是不能用浏览器发请求）。
    ``redirect:'follow'`` 让真 302 由浏览器自己跟完；站点的「跳转提示」页是 200 加 JS 倒数，
    得由调用方认正文里的目标再决定下一跳。``credentials:'same-origin'`` 带上整罐饼干。
    结果是一个 JSON 字符串：成功 ``{url, status, text}``；fetch 抛错
    ``{url:'', status:0, text:'', error:"…"}``。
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
    """页面内 GET 一趟：成回 ``{url,status,text}``，fetch 报错也回（带 ``error``）；意外回 None。"""
    try:
        raw = session.evaluate(build_page_fetch_script(url), True)
    except Exception:  # noqa: BLE001 —— CSP 拦脚本、换文档之类：这一趟就是「没问动」
        return None
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001 —— 浏览器回了个认不出的形状，按没回话处理
        return None
    if not isinstance(data, dict) or "text" not in data:
        return None
    return data


WATCH_BANNER_ID = "__xdaoWatchBanner"


def build_watch_banner_script(stamp: str = "", port: int | None = None) -> str:
    """给被盯的窗口钉一条「程序正在看这个窗口」的横条（v0.13.33）。

    原因：登录这条路历史上一直分不清「用户在操作哪扇窗」—— 程序读的是它挂着
    的那个实例的饼干罐，用户在另一扇长得一模一样的窗口里登录、点「应用」，程序
    这边就永远「取不到饼干」（实际运行中）。横幅只出现在**程序正在读的那扇
    窗**里：窗口上有条棕色横条 = 对；没有 = 你正站在别的窗口里，别看这里了。

    v0.13.35 两处补强（实际运行中：横幅在两扇窗里可能同时存在 —— 旧程序退出后
    它注入的横幅会**冻**在那扇幸存的窗里，用户分不清哪扇是活的）：

    * ``stamp`` 非空时文案尾带「【窗口号 XXXX】」，界面话术报同一个号 —— 直接比较
      就知道眼前这扇是否程序此刻在盯的；
    * 已存在的横幅**也刷新文案**（旧横幅带着旧号/旧版话术，不刷就成了假信号）。

    v0.13.46 两处改形（实际运行中：横条钉在页面**顶上**，把「我的饼干」列表的
    复选框与『应用』按钮压住了一半）：

    * 横条挪到**窗口底部**、字更小、只占一行 —— 站点的操作区都在上半屏，从此不再
      遮住要点的地方；横条本身 ``pointer-events:none``（点它等于点在页面上），
      只有右上角那个「×」收得起（v0.13.46 新增，用户可随时收起）；
    * 文案尾带端口（``port`` 非空时）——「窗口号 + 端口」两样一起报，日志里的
      ``接=端口…`` 与眼前的窗对得上号。拿到 userhash 后由
      :func:`remove_watch_banner` 把横条摘掉，不再留个假信号。

    规矩两条：**只在 X 岛站内的页面上出现**（横幅是给登录流程看的，别跑到别的
    网站顶上碍事），**幂等** —— 同一个 id 已经在就不重复钉（登录过程会刷好几页，
    worker 每一轮都注一次，绝不能越叠越厚）。全程吞异常：横幅是辅助说明，
    它出什么问题都不许把登录带崩。
    """
    text = (
        "串导出程序正在看这个窗口 —— 就在这里登录 X 岛；"
        "登录成功站点会自己带上你当前的饼干；"
        "十几秒还没拿到，就到「我的饼干」点一行『应用』。"
    )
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
    """把横条摘掉的页面脚本（v0.13.46）：拿到 userhash 之后就不该再挂着它。"""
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
    """往被盯的标签注入横幅（带窗口号/端口）；一切失败都咽掉，回一句状态码给测试用。"""
    try:
        return str(session.evaluate(build_watch_banner_script(stamp, port)))
    except Exception:  # noqa: BLE001 —— 横幅不许把登录带崩
        return ""


def remove_watch_banner(session: "CDPSession") -> str:
    """把横幅从被盯的标签上摘掉（v0.13.46）；同样一切失败都咽掉。"""
    try:
        return str(session.evaluate(build_remove_watch_banner_script()))
    except Exception:  # noqa: BLE001 —— 横幅不许把登录带崩
        return ""


def apply_leaf_cookie_in_browser(
    session: "CDPSession", urls: list[str] | None = None
) -> LeafCookie:
    """在浏览器页面里把「列表 → 应用 → 导出」走一遍，全程 fetch、不导航（v0.13.30）。

    增加该处理路径的原因是（实际运行中）：HTTP 重放被弹回登录页、浏览器里回帖却成功 ——
    差的是客户端长相（UA/头/TLS 指纹），不是会话。页面内 fetch 由浏览器自己发，身份**天然
    全等**，把这些变量一次消掉；它不导航，所以不会重演 v0.13.21 的「把用户拖去站点倒计时页
    原地重载」。协议照 :meth:`XdaoClient.apply_cookie`（v0.6.1 起线上跑通）逐条搬：
    GET「饼干」列表 → 认「跳转提示」页跟跳（相对地址按当前落点补全）→ 正则/``<td>`` 两样
    认 id → GET ``switchTo``（主站就是在这趟的响应里把 userhash 种进罐）→ GET ``export``
    从正文抠值 → 读罐兜底。任何一步没成都带一句人话回来，界面层照旧回落 HTTP 重放。
    """
    from .client import XdaoClient  # 局部导入：避开与 client 的循环依赖

    try:
        current = str(session.current_url() or "")
    except Exception:  # noqa: BLE001 —— 读地址的意外也算「这一趟没问动」
        current = ""
    if not current:
        return LeafCookie(None, "浏览器窗口里现在没有可读的页面，页面内领饼干这条路走不了。")
    host = urllib.parse.urlsplit(current).hostname or ""
    if "nmbxd1" not in host:
        # v0.13.33：地址读得到、可 host 为空（about:blank、data: 这类）以前会**直通** ——
        # fetch 落在非站内的文档里，`credentials:'same-origin'` 一块饼干也不发，
        # 站点必然把它当陌生人弹回登录页，界面就谎报「这个窗口里的登录没成」
        # （实际运行时复现 排查时发现的口径漏洞：那句话得留着说真弹回的场景）。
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
        # 兼容只有表格、没有链接的写法：每行第二个单元格是 id（同 apply_cookie）。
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
    # switchTo 的响应正是主站把 userhash 种进罐的那一趟；这一跳没问动也继续往下 ——
    # 值可能已经种上了，导出与读罐各认一遍再说。
    _fetch_in_page(session, f"{_cookie_action_base()}switchTo/id/{cookie_id}.html")
    export = _fetch_in_page(session, f"{_cookie_action_base()}export/id/{cookie_id}.html")
    value = userhash_from_export_text(str(export.get("text") or "")) if export else None
    if not value:
        value = read_userhash_cookie(session, urls)
    if value:
        return LeafCookie(value, "")
    return LeafCookie(None, "浏览器里应用了饼干，可导出页正文和罐里都没看到 userhash。")
