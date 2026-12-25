"""浏览器实例的启动、退出与资源释放。"""

from __future__ import annotations

import shutil
import threading
import time
from pathlib import Path

from ..cdp import CdpError
from .defaults import LOGIN_URL
from .discovery import BrowserInfo


class LoginBrowser:
    """管理独立的登录浏览器。进入上下文时启动并等待调试端口，退出时释放资源。

    浏览器通过 --remote-debugging-port=0 选择空闲端口，避免多个实例冲突。
    """

    def __init__(
        self,
        info: BrowserInfo,
        profile: Path,
        proxy: str = "",
        timeout: float = 20.0,
        start_url: str = LOGIN_URL,
        *,
        headless: bool = False,
        attach_live: bool = True,
    ) -> None:
        from .. import browser_login

        self.info = info
        self.profile = Path(profile)
        #: 实际使用的资料目录。
        self._profile = Path(profile)
        self._profile_note = ""
        self._browser_note = ""
        self._census_note = ""
        self._handoff_note = ""
        #: 各候选的启动错误，按尝试顺序记录。
        self._attempt_notes: list[str] = []
        self.proxy = proxy
        self.timeout = timeout
        self.start_url = start_url or LOGIN_URL
        #: PDF 渲染使用无头模式，登录需要可见窗口。
        self.headless = bool(headless)
        #: PDF 渲染需独立页面，不能复用登录窗口。
        self.attach_live = bool(attach_live)
        #: 复用的窗口没有对应的启动进程，关闭时按目录清理。
        self._attached = False
        #: 浏览器自检只测试指定浏览器和目录，禁用回退。
        self.fallback_profiles = True
        #: 当前尝试创建的临时资料目录。
        self.temp_profile: Path | None = None
        #: 保留所有尝试创建的目录，供会话结束时统一清理。
        self._temp_dirs: list[Path] = []
        #: 启动期间的临时 stderr 日志。
        self._stderr_log: Path | None = None
        self.process: browser_login.subprocess.Popen[bytes] | None = None
        self.port = 0
        self.ws_path = ""
        self.browser_ws_url = ""

    @property
    def profile_note(self) -> str:
        """切换资料目录时显示的说明。"""
        return self._profile_note

    @property
    def browser_note(self) -> str:
        """切换浏览器时显示的说明。"""
        return self._browser_note

    @property
    def handoff_note(self) -> str:
        """启动进程退出后，记录窗口是否已由其他进程接管。"""
        return self._handoff_note

    @property
    def attempt_notes(self) -> tuple[str, ...]:
        """按尝试顺序记录候选浏览器和资料目录的启动失败原因，仅用于日志。"""

        return tuple(self._attempt_notes)

    @property
    def census_note(self) -> str:
        """启动前的窗口检查和复用结果，未检查时为空串。"""
        return self._census_note

    @property
    def used_profile(self) -> Path:
        """当前使用的资料目录，复用或切换目录后可能与 profile 不同。"""
        return self._profile

    def start(self) -> "LoginBrowser":
        """启动浏览器，等待读取调试端口。

        允许回退时，依次尝试新临时目录、配置目录和备用目录。启动时退出、目录
        不可用或调试接口未就绪时可换目录重试，必要时更换浏览器。全部失败时
        保留首个异常，仅在持久目录连续启动失败且未被占用时将其改名备份。
        """
        from .. import browser_login

        if self.process is not None:
            return self
        # 自检和 PDF 渲染均不复用登录窗口。
        if self.fallback_profiles and self.attach_live:
            attached = self._try_attach_live()
            if attached is not None:
                return attached
        browsers = (
            browser_login.browser_candidates(self.info) if self.fallback_profiles else [self.info]
        )
        first_error: BaseException | None = None
        dead_on_startup = False
        #: 只对持久目录累计连续的启动失败次数。
        dead_persistent = False
        attempt_no = 0
        for browser in browsers:
            if browser != self.info:
                self.info = browser
                self._browser_note = f"{browsers[0].name} 起不来，这次改用 {browser.name}。"
            # 每个浏览器单独创建临时目录，避免重用上次已清理的路径。
            candidates = (
                [self._fresh_candidate(), self.profile, *browser_login.fallback_profile_dirs(self.profile)]
                if self.fallback_profiles
                else [self.profile]
            )
            for index, chosen in enumerate(candidates):
                try:
                    return self._launch(chosen)
                except Exception as exc:  # noqa: BLE001  按异常类型判断是否可以重试
                    attempt_no += 1
                    self._attempt_notes.append(
                        f"第 {attempt_no} 扇没成：{self.info.name} 开在 "
                        f"{self._attempt_profile_label(chosen)}，"
                        f"{browser_login._first_line_of(exc)}"
                    )
                    self._reset_process()
                    if browser_login._is_our_profile_dir(chosen, self.profile):
                        # 启动进程退出后，窗口可能仍由其他进程持有。
                        browser_login.kill_profile_processes(chosen)
                    if first_error is None:
                        first_error = exc
                    if browser_login._dead_on_startup(exc):
                        dead_on_startup = True
                        if chosen == self.profile:
                            dead_persistent = True
                    elif not (browser_login._profile_failure(exc) or browser_login._devtools_read_failure(exc)):
                        raise
                    if index == 0:
                        self._profile = chosen
            if not self.fallback_profiles:
                break
        # 清理所有尝试创建的目录，保留最早的错误供诊断。
        self.cleanup_temp_profile()
        if first_error is None:  # pragma: no cover  候选至少包括指定浏览器
            raise CdpError(f"启动 {self.info.name} 失败：找不到可用的浏览器资料目录。")
        if dead_on_startup:
            quarantined = self._quarantine_dead_persistent(dead_persistent)
            message = (
                f"{first_error}\n\n"
                "试过的每个资料目录都是刚起来就退出（多半是目录里的旧状态坏了，"
                "或者被安全软件拦下）。可以试着关掉安全软件的浏览器防护再点一次，"
                "或者改用「直接粘贴饼干登录」。"
            )
            if quarantined is not None:
                message += (
                    f"\n\n那份持久资料目录已经连着 {browser_login.DEAD_PROFILE_STRIKES} 次没起来，"
                    f"程序把它改名留在原地了：{quarantined}。"
                    "里面的登录状态一点没动，想留就留着；下次登录会用一份全新的目录。"
                )
            raise CdpError(message) from first_error
        raise first_error

    def _quarantine_dead_persistent(self, dead_persistent: bool) -> Path | None:
        """持久资料目录连续启动失败达阈值后，改名保留原目录。

        只记录该目录本次启动即退出的情况。跳过临时目录和仍在使用的目录。
        """
        from .. import browser_login

        if not dead_persistent or browser_login._is_our_profile_dir(self.profile, self.profile):
            return None
        if not self.profile.exists() or browser_login._profile_in_use(self.profile):
            return None
        count = browser_login._note_dead_profile_strike(self.profile, f"{self.info.name} 刚起来就退出")
        if count < browser_login.DEAD_PROFILE_STRIKES:
            return None
        return browser_login._quarantine_profile_dir(self.profile)

    def _adopt_process_side_findings(self, live: list[Path]) -> list[Path]:
        """用进程列表补充按路径查找时遗漏的程序窗口。

        可连接或仍在启动的目录加入 live。其余目录尝试清理，返回已请求清理的目录。
        """
        from .. import browser_login

        known = {str(path).lower() for path in live}
        reaped: list[Path] = []
        for found in browser_login.program_profile_dirs(self.profile):
            key = str(found).lower()
            if key in known:
                continue
            known.add(key)
            if browser_login._profile_in_use(found) or browser_login._is_starting_window(found):
                live.append(found)
                continue
            browser_login._kill_processes_using_profile(found)
            reaped.append(found)
        return reaped

    def _try_attach_live(self) -> "LoginBrowser | None":
        """复用程序先前打开的登录窗口，未能连接时返回 None。

        合并端口检查和进程查询的结果，给仍在启动的窗口预留等待时间。
        多个窗口可用时优先选择有登录信息的窗口，检查结果记入 census_note。
        """
        from .. import browser_login

        live = browser_login.live_browser_dirs(self.profile)
        reaped = self._adopt_process_side_findings(live)
        if live:
            names = "、".join(path.name for path in live[:5])
            self._census_note = (
                f"开窗前普查：探到 {len(live)} 扇还活着的程序窗口（{names}）。"
            )
        else:
            self._census_note = "开窗前普查：没探到活着的程序窗口，这次是全新开的一扇。"
        if reaped:
            self._census_note += (
                f"进程侧探到 {len(reaped)} 扇端口失联的旧窗口（"
                f"{'、'.join(path.name for path in reaped[:5])}），已先收掉，"
                "免得它和当前程序使用的窗口混在一起。"
            )
        attachable = self._attachable_from(live)
        if not attachable:
            # 调试端口可能晚于窗口就绪。
            waited = browser_login.wait_for_attachable_window(self.profile, expect=len(live))
            if waited:
                self._census_note += (
                    f"宽限重探：等了一下，「{waited[0].name}」把调试端口接上了，直接接手。"
                )
                attachable = self._attachable_from(waited)
        if len(attachable) > 1:
            attachable = self._order_by_login(attachable)
        for chosen, port, ws_path in attachable:
            self._profile = chosen
            self.port = port
            self.ws_path = ws_path
            self.browser_ws_url = f"ws://127.0.0.1:{port}{ws_path}"
            # 复用窗口缺少 Popen 句柄，关闭时需按资料目录清理。
            self._attached = True
            self._profile_note = (
                f"接到之前开着的程序窗口上了（资料目录 {chosen}）。"
                "那个窗口里登录过就接着用；要重新登录也请在【这个】窗口里做。"
            )
            self._census_note += f"接手了「{chosen.name}」这一扇。"
            return self
        if live:
            self._census_note += "挨个问了一遍都没接上，照常新开一扇。"
        return None

    @staticmethod
    def _attachable_from(candidates: list[Path]) -> list[tuple[Path, int, str]]:
        """筛选可读取调试端口的资料目录。"""
        from .. import browser_login

        attachable: list[tuple[Path, int, str]] = []
        for chosen in candidates:
            try:
                port, ws_path = browser_login._parse_devtools_file(
                    (chosen / "DevToolsActivePort").read_text(encoding="utf-8", errors="replace")
                )
            except (OSError, CdpError):  # pragma: no cover  文件可能在检查后消失
                continue
            if port:
                attachable.append((chosen, port, ws_path))
        return attachable

    def _order_by_login(
        self, candidates: list[tuple[Path, int, str]]
    ) -> list[tuple[Path, int, str]]:
        """优先复用包含 userhash 的窗口，同组内保留原有顺序。"""
        from .. import browser_login

        scored: list[tuple[bool, tuple[Path, int, str]]] = []
        for item in candidates:
            port, ws_path = item[1], item[2]
            scored.append((bool(browser_login.window_userhash(f"ws://127.0.0.1:{port}{ws_path}")), item))
        logged = [item for flag, item in scored if flag]
        if not logged:
            return [item for _flag, item in scored]
        names = "、".join(item[0].name for item in logged[:5])
        self._census_note += (
            f"其中 {len(logged)} 扇的罐里留着登录痕迹（{names}），先接这一扇。"
        )
        return logged + [item for flag, item in scored if not flag]

    def _fresh_candidate(self) -> Path:
        """创建并立即登记临时目录，确保启动失败时也能清理。创建失败时沿用配置目录。"""
        from .. import browser_login

        try:
            fresh = browser_login.fresh_profile_dir()
        except OSError:  # pragma: no cover  无法创建临时目录时沿用配置目录
            return self.profile
        self.temp_profile = fresh
        if fresh not in self._temp_dirs:
            self._temp_dirs.append(fresh)
        return fresh

    def devtools_failure_hint(self) -> str:
        """重试调试接口期间检查浏览器进程。若已退出，返回失败原因以提前结束等待。"""
        process = self.process
        if process is None:
            return ""
        code = process.poll()
        if code is None:
            return ""
        return (
            f"{self.info.name} 刚起来就退出了（退出码 {code}），"
            "所以读不到它的调试接口。装了什么拦截软件的话先关掉再试，"
            "也可以改用「直接粘贴饼干登录」。"
        )

    def _reset_process(self) -> None:
        """清理失败的启动进程，允许使用其他目录重试。"""
        if self.process is None:
            return
        try:
            self.stop()
        except Exception:  # noqa: BLE001  保留原始启动错误
            self.process = None

    def _attempt_profile_label(self, chosen: Path) -> str:
        """返回用于启动日志的资料目录类型。"""
        from .. import browser_login


        if chosen == self.profile:
            return f"持久资料目录 {chosen}"
        if browser_login._is_our_profile_dir(chosen, self.profile):
            return f"临时资料目录 {chosen.name}"
        return f"目录 {chosen}"

    def _profile_note_for(self, chosen: Path) -> str:
        """根据实际使用的资料目录生成界面提示。"""
        if chosen == self.temp_profile:
            # 切换目录后，旧目录中的登录状态仍保留。
            return (
                f"这次用的是临时资料目录（{chosen}），"
                "关掉登录窗口后会自动清掉，不影响你自己的浏览器。"
            )
        if chosen == self.profile:
            # 持久资料目录可能恢复上次的页面，页面内容不能证明当前会话有效。
            return (
                f"这次用的是程序自己存的浏览器资料目录（{chosen}），"
                "它留着我们以前用这扇窗登录时打开过的页面——你在窗口里"
                "看到旧的『饼干列表』就是这么来的，跟你自己平时上网的"
                "浏览器无关。这一份的饼干会跨窗口留着，登录成功一次之后"
                "再开一般不用重登；要让这扇窗回到全新状态，关掉所有程序"
                "开的登录窗口后删掉这个文件夹即可（只动程序自己这份）。"
            )
        return f"配置目录里的浏览器资料用不了，这次改用了 {chosen}。"

    def _adopt_a_window_that_outlived_the_launcher(
        self,
        chosen: Path,
        stale_text: str | None,
        stale_mtime: float | None,
    ) -> "LoginBrowser | None":
        """启动进程退出后，检查其他进程是否已接管窗口。

        Chromium 可将窗口交给已有实例。新端口和沿用的旧端口都必须能响应，
        确认后直接复用该窗口，避免重复启动。
        """
        from .. import browser_login

        port_file = chosen / "DevToolsActivePort"
        deadline = time.monotonic() + browser_login.RELAUNCH_GRACE
        while True:
            try:
                text = port_file.read_text(encoding="utf-8", errors="replace")
                text_mtime = port_file.stat().st_mtime
            except OSError:
                text, text_mtime = "", 0.0
            if not text and stale_text is None:
                # 启动前后均无端口文件，无需等待进程接管。
                return None
            if text:
                fresh = browser_login._port_file_fresh(text, text_mtime, stale_text, stale_mtime)
                handed_over = stale_text is not None and not fresh
                if fresh or handed_over:
                    try:
                        port, ws_path = browser_login._parse_devtools_file(text)
                    except CdpError:
                        port, ws_path = 0, ""
                    if port and browser_login._profile_in_use(chosen):
                        if chosen == self.profile:
                            browser_login._clear_dead_profile_strikes(chosen)
                        self.port, self.ws_path = port, ws_path
                        self.browser_ws_url = f"ws://127.0.0.1:{port}{ws_path}"
                        self._profile_note = self._profile_note_for(chosen)
                        # 沿用复用窗口的清理方式。
                        self._attached = True
                        self._handoff_note = (
                            "启动进程把窗口交给了另一个进程、自己先退出了；"
                            "程序回头看见端口答话，直接认下这扇窗，没有再开第二扇。"
                        )
                        self._discard_stderr_log()
                        return self
                    if handed_over:
                        # 旧文件未更新且端口无响应，无需继续等待。
                        return None
            if time.monotonic() >= deadline:
                return None
            time.sleep(browser_login._POLL_INTERVAL)
        return None

    def _launch(self, chosen: Path) -> "LoginBrowser":
        """使用指定资料目录尝试启动一次浏览器。"""
        from .. import browser_login

        try:
            chosen.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            # 目录创建失败时由 start 决定是否换用备用目录。
            raise CdpError(f"浏览器资料目录用不了：{exc}") from exc
        if browser_login._is_our_profile_dir(chosen, self.profile) and chosen not in self._temp_dirs:
            # 仅登记程序创建的临时和备用目录，保留用户的持久资料目录。
            self._temp_dirs.append(chosen)
        port_file = chosen / "DevToolsActivePort"
        # 保留可能仍在使用的端口文件。以内容或修改时间的变化识别新端口。
        try:
            stale_text: str | None = port_file.read_text(encoding="utf-8", errors="replace")
            stale_mtime: float | None = port_file.stat().st_mtime
        except OSError:
            stale_text, stale_mtime = None, None
        # 暂存 stderr，便于启动失败时附上浏览器报告的原因。
        stderr_log: Path | None = browser_login._stderr_log_path()
        stderr_handle = None
        try:
            stderr_handle = open(stderr_log, "wb")
        except OSError:
            # 无法记录日志时仍应继续启动。
            stderr_handle, stderr_log = None, None
        self._stderr_log = stderr_log
        try:
            self.process = browser_login.subprocess.Popen(
                browser_login.build_args(
                    self.info,
                    chosen,
                    self.proxy,
                    self.start_url,
                    headless=self.headless,
                ),
                stdin=browser_login.subprocess.DEVNULL,
                stdout=browser_login.subprocess.DEVNULL,
                stderr=browser_login.subprocess.DEVNULL if stderr_handle is None else stderr_handle,
                # Windows 下避免额外显示控制台。
                creationflags=getattr(browser_login.subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            # 进程创建失败时不会进入目录重试，需立即清理临时资源。
            if stderr_handle is not None:
                # Windows 删除文件前需先关闭句柄。
                try:
                    stderr_handle.close()
                except OSError:  # pragma: no cover
                    pass
            self._discard_stderr_log()
            self.cleanup_temp_profile()
            raise CdpError(f"启动 {self.info.name} 失败：{exc}") from exc
        finally:
            if stderr_handle is not None:
                # 子进程已继承句柄，关闭父进程的副本以便读取日志。
                try:
                    stderr_handle.close()
                except OSError:  # pragma: no cover
                    pass

        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                # 先排除窗口已被其他进程接管的情况。
                adopted = self._adopt_a_window_that_outlived_the_launcher(
                    chosen, stale_text, stale_mtime
                )
                if adopted is not None:
                    return adopted
                # 在 stop 前读取原始退出码，避免被强制终止的状态覆盖。
                code = self.process.returncode
                message = (
                    f"{self.info.name} 刚起来就退出了（退出码 {code}）。"
                    "资料目录里的旧状态坏掉、或者被安全软件拦下时会这样；"
                    "程序会换一个干净目录、必要时再换一个浏览器重试。"
                )
                if code == 21:
                    # Windows 的 ERROR_NOT_READY 也可能出现在进程退出后的清理阶段。
                    message += "（这个码常常表示进程已经退出、收尾时才报出来，未必是崩溃原因。）"
                if code == 0 and stale_text is not None:
                    # 如果启动前已有端口文件，正常退出可能表示其他实例正在使用该目录。
                    message += (
                        "（这份目录启动前就有一扇窗开着、留着端口文件；浏览器遇到这种"
                        "情况通常把要开的页面交给那一扇、自己就退出了，这一条多半如此。）"
                    )
                tail = self._stderr_tail_note()
                if tail:
                    message += f"（浏览器自己最后几行话：{tail}）"
                self.stop()
                raise CdpError(message)
            if port_file.exists():
                try:
                    text = port_file.read_text(encoding="utf-8", errors="replace")
                    text_mtime = port_file.stat().st_mtime
                except OSError:  # pragma: no cover  端口文件可能已被删除
                    text, text_mtime = "", 0.0
                # 仅接受启动后更新的端口文件。
                if not browser_login._port_file_fresh(text, text_mtime, stale_text, stale_mtime):
                    time.sleep(browser_login._POLL_INTERVAL)
                    continue
                try:
                    # 文件可能尚未写完。
                    self.port, self.ws_path = browser_login._parse_devtools_file(text)
                except CdpError:
                    self.port, self.ws_path = 0, ""
                if self.port:
                    if chosen == self.profile:
                        # 成功启动后重置连续失败计数。
                        browser_login._clear_dead_profile_strikes(chosen)
                    self.browser_ws_url = f"ws://127.0.0.1:{self.port}{self.ws_path}"
                    self._profile_note = self._profile_note_for(chosen)
                    self._discard_stderr_log()
                    return self
            time.sleep(browser_login._POLL_INTERVAL)

        tail = self._stderr_tail_note()
        self.stop()
        message = (
            f"等了 {self.timeout:g} 秒还没等到 {self.info.name} 的调试端口。"
            "请确认浏览器能正常打开；装了安全软件时也可能拦下调试端口。"
        )
        if tail:
            message += f"（浏览器自己最后几行话：{tail}）"
        raise CdpError(message)

    def devtools_http(self, path: str) -> str:
        """返回 CDP 调试接口的 HTTP 基址。"""
        if not self.port:
            raise CdpError("浏览器还没启动，调试端口未知。")
        return f"http://127.0.0.1:{self.port}/{path.lstrip('/')}"

    def _discard_stderr_log(self) -> None:
        """尝试删除临时 stderr 日志，忽略文件占用等错误。"""
        path, self._stderr_log = self._stderr_log, None
        if path is None:
            return
        try:
            path.unlink()
        except OSError:
            pass

    def _stderr_tail_note(self) -> str:
        """读取并清理启动日志，读取失败时返回空串。"""
        from .. import browser_login

        path = self._stderr_log
        if path is None:
            return ""
        note = browser_login._read_stderr_tail(path)
        self._discard_stderr_log()
        return note

    def stop(self) -> None:
        """关闭浏览器并清理临时资源，允许重复调用。"""
        from .. import browser_login

        process, self.process = self.process, None
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
            try:
                process.wait(timeout=browser_login._STOP_GRACE)
            except browser_login.subprocess.TimeoutExpired:
                browser_login._kill_process_tree(process)
                try:
                    process.wait(timeout=5.0)
                except (browser_login.subprocess.TimeoutExpired, OSError):
                    pass
        if self._attached:
            # 复用或接管的窗口需要按资料目录清理。
            browser_login.kill_profile_processes(self._profile)
            self._attached = False
        self._discard_stderr_log()
        self.cleanup_temp_profile()

    def cleanup_temp_profile(self) -> bool:
        """尝试删除本次会话创建的临时和备用目录，返回是否至少清理了一个目录。

        持久资料目录不在清理范围内。跳过调试端口仍响应的目录，对占用中的文件
        在 TEMP_PROFILE_WAIT 内重试。保留完整路径清单，以便处理后续重建的目录。
        """
        from .. import browser_login

        targets = list(self._temp_dirs)
        if self.temp_profile is not None and self.temp_profile not in targets:
            targets.append(self.temp_profile)
        self.temp_profile = None
        if not targets:
            return False
        deleted = False
        for profile in targets:
            if not profile.exists():
                continue
            if browser_login._profile_in_use(profile):
                # 端口仍响应时保留目录，后续清理时重新检查。
                if profile not in self._temp_dirs:
                    self._temp_dirs.append(profile)
                continue
            if browser_login._IS_WINDOWS:
                # 进程查询可能阻塞界面，在后台执行，目录删除仍由当前线程重试。
                try:
                    threading.Thread(
                        target=browser_login._kill_processes_using_profile,
                        args=(profile,),
                        name="xdao-kill-profile-processes",
                        daemon=True,
                    ).start()
                except RuntimeError:  # pragma: no cover  无法启动线程时继续尝试删除
                    pass
            deadline = time.monotonic() + browser_login.TEMP_PROFILE_WAIT
            while True:
                shutil.rmtree(profile, ignore_errors=True)
                if not profile.exists():
                    deleted = True
                    break
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.25)
        return deleted

    def __enter__(self) -> "LoginBrowser":
        return self.start()

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> bool:
        self.stop()
        return False
