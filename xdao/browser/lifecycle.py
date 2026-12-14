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
    """一个等着用户去登录的浏览器窗口。

    用 ``with`` 用：进入时启动并等端口出现，退出时关掉。
    调试端口固定写 ``--remote-debugging-port=0``，由浏览器自己挑空闲端口，
    避免和当前实例或其他程序的端口撞车。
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
        #: 这次真正用的浏览器资料目录（换了备用目录时和 ``profile`` 不一样）。
        self._profile = Path(profile)
        #: 换了目录时留给用户看的一句话（见 :attr:`profile_note`）。
        self._profile_note = ""
        #: 换了一个浏览器时留给用户看的一句话（见 :attr:`browser_note`）。
        self._browser_note = ""
        #: 开窗前「活着的程序窗口普查」结果一句话（见 :attr:`census_note`）。
        self._census_note = ""
        #: 启动进程先退出、窗口留下来时认下那扇窗的一句话（见 :attr:`handoff_note`）。
        self._handoff_note = ""
        #: 这一次启动逐个候选试下来，每一次失败各留一句话（v0.17.5）。
        #: 只进运行日志，不改任何行为 —— 实际运行中「一次点击弹出好几扇窗」时，
        #: 这几行是唯一能对出「哪一扇试过、放弃原因」的证据。
        self._attempt_notes: list[str] = []
        self.proxy = proxy
        self.timeout = timeout
        self.start_url = start_url or LOGIN_URL
        #: 不显示窗口（v0.17.3：PDF 渲染用）。登录那条路必须看得见窗口。
        self.headless = bool(headless)
        #: 启动时要不要复用之前开着的程序窗口（v0.17.3 收口成参数）。
        #: PDF 渲染不能接 —— 它要的是干净的一次性页面，不是用户正在用的那扇窗。
        self.attach_live = bool(attach_live)
        #: 这次是**复用**了别人开着的窗口、而不是自己 Popen 出来的（见 :meth:`stop`）。
        self._attached = False
        #: 现场目录起不来时要不要换备用资料目录 / 换浏览器。登录那条路要（见 :meth:`start`），
        #: 但 ``--check-browser`` 那种「如实回答这一个浏览器行不行」的探测里必须关掉。
        self.fallback_profiles = True
        #: 这次启动建出来的那个临时资料目录；没建就是 None。**建出来就记上**
        #: （不是等浏览器起来才记）：失败尝试也会把目录建出来，收尾时要一并删掉。
        self.temp_profile: Path | None = None
        #: 这次会话**建过的每一个**临时资料目录（换浏览器时会各拿一个新的）。
        #: 收尾时按这张清单挨个删 —— 见 :meth:`cleanup_temp_profile`。
        self._temp_dirs: list[Path] = []
        #: 这次启动给浏览器 stderr 留的临时日志（v0.13.40）；起好或报错之后都会删，
        #: 见 :meth:`_stderr_tail_note` 与 :meth:`_discard_stderr_log`。
        self._stderr_log: Path | None = None
        self.process: browser_login.subprocess.Popen[bytes] | None = None
        self.port = 0
        self.ws_path = ""
        self.browser_ws_url = ""

    @property
    def profile_note(self) -> str:
        """启动时若换了 profile 目录，这里记着一句给用户看的话。"""
        return self._profile_note

    @property
    def browser_note(self) -> str:
        """启动时若换了一个浏览器，这里记着一句给用户看的话。"""
        return self._browser_note

    @property
    def handoff_note(self) -> str:
        """启动进程先退出、窗口被交到别的进程时，记一句给用户看的话（v0.17.4）。

        补充该提示的原因是：用户看到的只是「窗口出来了」，而程序这边差一点就把这扇窗判成
        「刚起来就退出」再开一扇。这句话写进运行日志，事后核对「实际开没开第二扇」
        时，它是唯一的一手证据。
        """
        return self._handoff_note

    @property
    def attempt_notes(self) -> tuple[str, ...]:
        """这一次启动里每个失败候选各留一句话（v0.17.5）。

        设计依据：运行环境 2026-10-18 的用户**只点了一次**「用浏览器登录」，桌上却
        17 秒里多出四扇窗。而日志里只有最后成功那一句 —— 候选表试了几个目录、
        每个候选被放弃的原因，全被内部消化掉了，事后无从对账。这些行只写日志，
        不占登录对话框、也不改重试节奏：看得见的东西归界面，查案用的归日志。
        """

        return tuple(self._attempt_notes)

    @property
    def census_note(self) -> str:
        """开窗前探到几扇「还活着的程序窗口」、是否复用（v0.13.35）。

        复现时的谜团只剩一种解释没被排除：用户登录的那扇窗和程序读罐的那扇
        不是同一扇（旧窗口带着**冻住的横幅**幸存）。这一句把普查结果写进运行日志，
        和「读罐对账」的罐名并排，直接确认。没做普查（``fallback_profiles`` 关掉）
        时是空串。
        """
        return self._census_note

    @property
    def used_profile(self) -> Path:
        """这次**真正在用**的资料目录（复用/换目录后与 ``profile`` 可能不同）。"""
        return self._profile

    def start(self) -> "LoginBrowser":
        """启动浏览器并等它把调试端口写出来。

        **先试一个全新的临时资料目录**（v0.13.9 起，见 :func:`fresh_profile_dir`），
        再试配置目录里那个 ``browser-profile``，最后才是别的备用目录。

        调整候选顺序的依据是：实际运行中出现过「点『用浏览器登录』永远是『刚起来就退出
        （退出码 21）』，可自检里那个『试浏览器』明明说 Edge 起得来」。两边的差别
        就在资料目录 —— 自检每次都用新的临时目录，登录用的是配置目录里那个**从上
        一次登录留到现在的**目录，里面存着会话状态，坏掉之后每次都同一个下场。
        换个空目录就好，可那次要等到把 ``browser-profile`` 试完才轮到它，用户只看
        得见一句「打开浏览器失败」。登录窗口本来就是临时的，没必要赌那个旧目录。

        ``profile`` 仍然留在候选里：那是用户自己配置目录下的位置，能起来时用它
        （里面可能有他上次登录过的痕迹），起不来才跳过。

        另一种实际运行中见过的失败是「调试端口写了、口却连不上」——进程当场没了，
        或者安全软件把本地调试端口拦了。前一种换一个干净资料目录就能起来，
        所以``_devtools_read_failure`` 也归到「换目录重试」那一类。

        还有一种是「浏览器刚起来就退出」（实际运行中量到过 Edge 退出码 21，
        用户装的是安全软件）。这类失败跟资料目录的内容有关：现场那个
        ``browser-profile`` 里存着上一次的会话状态，坏掉之后**每次**都是同一个
        下场，换个空目录就没事了。所以这一种也换目录重试（备用目录都是新建的），
        而且**当前浏览器试不出来就接着试下一个**（Edge → Chrome → …）：
        单独一个浏览器被拦下，不该让用户彻底用不了浏览器登录。

        v0.13.41：这一种失败如果**连着**栽在配置目录里那份持久资料目录
        （``browser-profile``）身上，程序不再只是绕过去 —— 换目录只是当前批次能登录，
        用户下次点还是同一个下场、读同一句错。所以攒够
        :data:`DEAD_PROFILE_STRIKES` 次就把它改名让位，见
        :meth:`_quarantine_dead_persistent`。

        v0.17.3：开窗前那次普查之后多了**宽限重探**（见 :meth:`_try_attach_live`）——
        刚弹出来、调试服务还在起步的那扇窗在端口普查眼里等于不存在，不等它就会
        在它旁边再开一扇，一次点击开出好几扇窗（运行环境 2026-10-18 的现场）。
        """
        from .. import browser_login

        if self.process is not None:
            return self
        # 先找「还开着的程序窗口」直接接上（v0.13.33，见 :meth:`_try_attach_live`）。
        # 只有登录这条路有「多扇窗互相错认」的问题；``--check-browser`` 那种
        # （fallback_profiles 为假）要如实回答现场目录行不行，不能去蹭别人的窗。
        # PDF 渲染（v0.17.3 起 ``attach_live`` 为假）也不能接：它要的是一次性的
        # 干净页面，蹭用户正在看的窗会把那个窗的页面抢走。
        # 探测必须赶在 :meth:`_launch` 里删旧端口文件之前 —— 删了就没处问死活。
        if self.fallback_profiles and self.attach_live:
            attached = self._try_attach_live()
            if attached is not None:
                return attached
        # 登录这条路（``fallback_profiles`` 为真）：新的临时目录排在最前，
        # 然后是用户配置目录里那个，最后是别的备用目录。
        # ``fallback_profiles`` 关掉时只试现场目录（供 --check-browser 如实回答）。
        browsers = (
            browser_login.browser_candidates(self.info) if self.fallback_profiles else [self.info]
        )
        first_error: BaseException | None = None
        dead_on_startup = False
        #: 这一次持久资料目录（配置目录里那份 ``browser-profile``）**自己**也是
        #: 「刚起来就退出」。只有它中招才值得记账 / 让位 —— 临时目录是当前批次新建的，
        #: 坏了删掉再建一份就是（见 v0.13.41 的 :meth:`_quarantine_dead_persistent`）。
        dead_persistent = False
        attempt_no = 0  # 第几扇窗（v0.17.5：失败也留一行进日志）
        for browser in browsers:
            if browser != self.info:
                # 上一个浏览器起不来：换一个（用户机器上通常 Edge 与 Chrome 都有）。
                self.info = browser
                self._browser_note = f"{browsers[0].name} 起不来，这次改用 {browser.name}。"
            # 候选表**每个浏览器各算一次**，第一个候选每次都新建一个临时目录。
            # 每个浏览器独立维护候选表：实际运行中量到过「第一个浏览器把临时目录试败、目录当场
            # 删掉，换下一个浏览器时第一个候选还是那个路径，``_launch`` 的 mkdir 又把它
            # 建出来，可这时 ``temp_profile`` 已经清空了 —— 那一份空壳就永远没人删」。
            # 换浏览器就换个干净目录，既躲开这个坑，也更合「每次都试空目录」的本意。
            candidates = (
                [self._fresh_candidate(), self.profile, *browser_login.fallback_profile_dirs(self.profile)]
                if self.fallback_profiles
                else [self.profile]
            )
            for index, chosen in enumerate(candidates):
                try:
                    return self._launch(chosen)
                except Exception as exc:  # noqa: BLE001 —— 下面按错误码决定要不要继续试
                    attempt_no += 1
                    # v0.17.5：失败先记账再收拾现场。候选表最多五个目录 ×
                    # 两个浏览器，每一次尝试都记一句 —— 这是事后判断「桌上多出来
                    # 的那几扇是哪一步开的」唯一的依据。
                    self._attempt_notes.append(
                        f"第 {attempt_no} 扇没成：{self.info.name} 开在 "
                        f"{self._attempt_profile_label(chosen)}，"
                        f"{browser_login._first_line_of(exc)}"
                    )
                    self._reset_process()
                    if browser_login._is_our_profile_dir(chosen, self.profile):
                        # v0.17.4：当前批次起的窗可能还活着（启动进程先退、窗口留了
                        # 下来），按目录收干净再试下一个候选。不收的话，候选表里每
                        # 试一个就在桌上多一扇 —— 实际运行环境 2026-10-18 就是这么堆出五扇的。
                        browser_login.kill_profile_processes(chosen)
                    if first_error is None:
                        first_error = exc
                    if browser_login._dead_on_startup(exc):
                        # 这一种换目录 / 换浏览器都有可能救回来，别当场放弃。
                        dead_on_startup = True
                        if chosen == self.profile:
                            # 连用户配置目录里那份持久目录都栽了 —— 这份账要跨进程记
                            # （见 :meth:`_quarantine_dead_persistent`）。
                            dead_persistent = True
                    elif not (browser_login._profile_failure(exc) or browser_login._devtools_read_failure(exc)):
                        raise
                    if index == 0:
                        # 头一次失败就换目录重试，用户只会在界面上看到一句说明。
                        self._profile = chosen
            if not self.fallback_profiles:
                # 只问「这一个浏览器行不行」时，别同时把别的浏览器也启起来。
                break
        # 备用目录和其它浏览器都不行：如实把原始错误报上去，别拿最后一次的错盖掉真原因。
        # 报错之前再确认一次临时目录都收干净了 —— 失败路径上 ``_launch`` / ``_reset_process``
        # 已经各收过一轮，这里是兜底：以后新加失败分支时忘了收，也不会在 %TEMP% 里留东西。
        self.cleanup_temp_profile()
        if first_error is None:  # pragma: no cover —— browsers 至少有一个，走不到这儿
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
                # v0.13.41：这份持久目录连着栽了这么多次，留着它只会让下次还是同一个
                # 下场。改名让位（一个字都不删）之后，下一次登录从一份干净目录开始。
                message += (
                    f"\n\n那份持久资料目录已经连着 {browser_login.DEAD_PROFILE_STRIKES} 次没起来，"
                    f"程序把它改名留在原地了：{quarantined}。"
                    "里面的登录状态一点没动，想留就留着；下次登录会用一份全新的目录。"
                )
            raise CdpError(message) from first_error
        raise first_error

    def _quarantine_dead_persistent(self, dead_persistent: bool) -> Path | None:
        """持久资料目录一次次「刚起来就退出」时，把它改名让位（v0.13.41）。

        设计目的：实际运行中「这一份目录的旧状态坏了」是**每次**都同一个下场 ——
        用户点一次「用浏览器登录」，程序照旧把它当候选、照旧失败，界面上看不出任何
        变化，只能一遍遍读同一句错。可它又是用户自己的目录（存着他上次的登录状态），
        程序没有权力替他删。

        所以口径是两句话：**连着** :data:`DEAD_PROFILE_STRIKES` 次都栽在它身上，才认
        定它没救了；确认之后只**改名**（:func:`_quarantine_profile_dir`），一个字都不删。

        三条不许动手的底线：当前批次它自己没出过「刚起来就退出」（``dead_persistent``
        为假）、它不属于项目该收尾删的那几族（``--check-browser`` 自建在 %TEMP% 里的
        那份归 :meth:`cleanup_temp_profile` 管，改名反而会让它没人收）、以及
        **端口还答话**（那说明有一扇窗正开着它 —— 那是「地上两个罐」的现场，不是
        死目录，见 :meth:`_try_attach_live`）。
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
        """进程侧普查的补刀：端口普查只认「名字猜得到」的目录，这一手直接问操作系统（v0.13.37）。

        复现时的现场：用户硬刷新都不弹回的饼干窗，端口普查却报「没探到」——
        那扇窗的 DevToolsActivePort 早被哪一轮 ``_launch`` 预删了，备用目录的名字
        又带着**当时进程**的 PID，新进程猜不出。凡是进程侧探到的自家目录：
        端口还答话的（只是名字猜不到）补进复用候选名单；端口已经失联的僵尸窗**先收掉**
        ——留着它，用户在那扇窗里登录、点「应用」，程序当前批次的新罐永远看不见，
        两边又对不上。收掉之后照常开新窗，世界上重新只有一扇程序窗口、一个罐。

        返回真正被点去收掉的僵尸目录（活目录就地追加进 ``live``）。只读不改端口
        逻辑；杀进程复用 :func:`_kill_processes_using_profile`（受它的开关保护，
        测试里两个都能替身）。

        v0.17.3：**正在启动**的那扇窗不许收 —— 端口文件刚写出来、调试服务还没开始
        收连接时，它在端口普查眼里和「僵尸窗」长得一模一样，但它是活的正要用的那扇。
        收掉它等于把用户眼前刚弹出来的窗当场掐死（运行环境 2026-10-18 现场「第一扇莫名
        关掉、第二扇报 Edge 意外关闭」）。这一类一律补进 ``live``，交给
        :func:`wait_for_attachable_window` 去等它把端口接上。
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
                # 端口还答话（只是名字猜不到）或者刚启动还没答话：都补进复用候选名单。
                live.append(found)
                continue
            browser_login._kill_processes_using_profile(found)
            reaped.append(found)
        return reaped

    def _try_attach_live(self) -> "LoginBrowser | None":
        """上次程序开的浏览器窗口还开着，就直接接上它（v0.13.33）。

        设计目的：v0.13.9 起每次尝试都换一份新临时目录、开一扇新窗口。
        上一次那扇要是还开着（程序被强杀、或收尾没杀掉浏览器的场景），用户在
        眼前那扇里登录、点「应用」，程序盯的却是当前批次的新罐 —— 两边永远对不上，
        「每次都手动点了应用还是抓不到饼干」（实际运行中）就是这个样子。
        复用之后世界上同一时刻只有一扇程序窗口、一个罐。
        接法跟 :meth:`_launch` 拿到端口后一模一样：端口和 WebSocket 路径都从
        那扇窗自己的 ``DevToolsActivePort`` 里读。接不上（中途退了、文件读不动）
        就回 None，照常新开。

        v0.13.35：无论接没接上，都把**普查结果**记进 :attr:`census_note`（探到几扇、
        目录叫什么、接的是哪扇）。复现时的教训：「程序读空罐、用户 F12 却有
        饼干」只要发生在两扇窗之间就永远解释不通，而旧窗口的横幅会**冻**在原地装
        成活的 —— 光看横幅分不清。日志里有了这句，配上「读罐对账」的罐名，直接确认。

        v0.13.37 补刀：端口普查只认「名字猜得到」的目录，实际运行中 现场那扇
        硬刷新都不弹回的饼干窗偏偏猜不到 —— 端口文件早被哪轮 ``_launch`` 预删了。
        于是普查瞎报「没探到」、又开一扇，世界上出现两个罐。现在问完端口再问进程
        （:meth:`_adopt_process_side_findings`）：端口失联的僵尸窗**先收掉**，
        名字猜不到但端口还答话的补进复用候选名单。

        v0.13.38 两处补刀。一是 :meth:`_launch` 不再删别人的端口文件了，复现过程中的
        另一半成因就此消掉（那一手原本怕读到过期端口，代价是把还开着的窗弄瞎）。
        二是**多扇窗时先问罐**：不再是「按端口文件时间戳挑第一扇」——那跟「哪扇窗
        登录过」没有半点关系——而是挨个问一遍（:func:`window_userhash`），罐里真有
        userhash 的那扇优先复用（见 :meth:`_order_by_login`），普查句里也点名
        「几扇里几扇留着登录痕迹」。实际运行中 那种「用户在 A 窗登录、程序接 B 窗
        空罐」的错认，从这一版起要么不发生、要么在日志里一眼看得见。

        v0.17.3：**宽限重探**。端口普查只问「端口答不答话」，刚弹出来、调试服务还在
        起步的那扇在它眼里等于不存在。运行环境 2026-10-18 的日志里
        ``[17:49:31] 开窗前普查：没探到活着的程序窗口`` 与 18 秒后的
        ``逐窗=端口60463 …`` 直接矛盾 —— 那一次点击开出了好几扇窗。现在普查完要是
        没接上，先用 :func:`wait_for_attachable_window` 给正在启动的那扇一点时间。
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
        # 端口文件读得动、里面真有端口的，才算能接上的候选（读不动＝探测和读之间它退了）。
        attachable = self._attachable_from(live)
        if not attachable:
            # v0.17.3 宽限重探：正在启动的那扇还没把端口接上，等它，别在旁边再开一扇。
            waited = browser_login.wait_for_attachable_window(self.profile, expect=len(live))
            if waited:
                self._census_note += (
                    f"宽限重探：等了一下，「{waited[0].name}」把调试端口接上了，直接接手。"
                )
                attachable = self._attachable_from(waited)
        # v0.13.38：多扇窗时先问罐、把有登录痕迹的那扇排前面（见 :meth:`_order_by_login`）。
        if len(attachable) > 1:
            attachable = self._order_by_login(attachable)
        for chosen, port, ws_path in attachable:
            self._profile = chosen
            self.port = port
            self.ws_path = ws_path
            self.browser_ws_url = f"ws://127.0.0.1:{port}{ws_path}"
            # v0.17.3：这扇窗不是项目 Popen 出来的，stop() 只终结 process 就会漏掉它 ——
            # 实际运行中「程序退了、Edge 还开着」那一族就是这么留下的。记一笔，收尾时按
            # 资料目录把进程收掉（见 kill_profile_processes）。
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
        """从资料目录表里挑出「端口文件读得动、且真有端口」的那些（v0.17.3 抽出）。"""
        from .. import browser_login

        attachable: list[tuple[Path, int, str]] = []
        for chosen in candidates:
            try:
                port, ws_path = browser_login._parse_devtools_file(
                    (chosen / "DevToolsActivePort").read_text(encoding="utf-8", errors="replace")
                )
            except (OSError, CdpError):  # pragma: no cover —— 探测和读之间它退了
                continue
            if port:
                attachable.append((chosen, port, ws_path))
        return attachable

    def _order_by_login(
        self, candidates: list[tuple[Path, int, str]]
    ) -> list[tuple[Path, int, str]]:
        """多扇窗里把「罐里有 userhash」的排到前面（v0.13.38）。

        原因：存在两扇活动窗口时 —— 用户眼前那扇罐里有 userhash，程序却接上了
        另一扇空罐，于是「F12 里明明有饼干、程序说没有」，怎么点「应用」都对不上。
        旧逻辑是「按端口文件时间戳挑第一扇」，可「谁最后开的」和「谁登录过」毫无关系。
        现在直接问罐（:func:`window_userhash`），并在普查句里点名，一眼能看出接的是谁。

        都没有登录痕迹时**保持原顺序**（端口文件时间倒序，最新那扇在前）：这时候没有
        更好的判据，别自作主张重排 —— 每次开窗挑中另一扇会让横幅跟着乱跳。
        """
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
        """这次要用的新临时资料目录；建不出来就退回现场目录（让 start() 照常跑）。

        **建出来就立刻记在 ``self.temp_profile`` 与 ``self._temp_dirs`` 上**（不是等
        浏览器起来才记）：实际运行中量过，「起来就退」的失败尝试也会把目录建出来、里面还
        落进一二十个文件，只在成功那一步才记的话，这些目录永远没人删 —— 一连失败几次
        就在 %TEMP% 里攒一堆空壳。记下来之后无论后面哪一步失败，收尾都会把它删掉。
        """
        from .. import browser_login

        try:
            fresh = browser_login.fresh_profile_dir()
        except OSError:  # pragma: no cover —— 拿不到临时目录时不该把登录整条掐掉
            return self.profile
        self.temp_profile = fresh
        if fresh not in self._temp_dirs:
            self._temp_dirs.append(fresh)
        return fresh

    def devtools_failure_hint(self) -> str:
        """读调试接口重试期间的一句提示：浏览器已经没了就返回死因，否则返回空串。

        重试期间需要该处理：读 ``/json/list`` 现在会在几秒预算内重试（端口文件出现
        和调试服务开始收连接之间有几百毫秒时差）。要是进程在这期间就退出了，
        等满预算是白等 —— 直接告诉用户浏览器没起来。返回空串表示「进程还在，
        继续等」。
        """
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
        """把上一次没起来的进程收干净，好让同一个对象再试一个目录。"""
        if self.process is None:
            return
        try:
            self.stop()
        except Exception:  # noqa: BLE001 —— 收尾失败不该盖住启动的真正错误
            self.process = None

    def _attempt_profile_label(self, chosen: Path) -> str:
        """这一扇窗开在哪种资料目录上，写日志用（v0.17.5）。"""
        from .. import browser_login


        if chosen == self.profile:
            return f"持久资料目录 {chosen}"
        if browser_login._is_our_profile_dir(chosen, self.profile):
            # 临时目录、以及配置目录里那些 browser-profile-<PID>-<时间戳> 都算这一族；
            # 名字本来就带着来历，日志里不必再细分是哪一种。
            return f"临时资料目录 {chosen.name}"
        return f"目录 {chosen}"

    def _profile_note_for(self, chosen: Path) -> str:
        """这次用的是哪一份资料目录，往界面上写一句（v0.13.37 / v0.17.4 收拢）。"""
        if chosen == self.temp_profile:
            # 登录这条路现在先试新建的临时目录（见 start()）。要在界面上
            # 需要说明资料目录切换，避免用户误以为旧登录状态被清除。
            return (
                f"这次用的是临时资料目录（{chosen}），"
                "关掉登录窗口后会自动清掉，不影响你自己的浏览器。"
            )
        if chosen == self.profile:
            # v0.13.37：落到配置目录那份**持久**资料目录时不能一声不吭。
            # 实际运行环境案例（2026-10-03 深夜）：临时目录在当前环境上起不来
            # （Edge 退出码 21 一族），每次都悄悄退到 browser-profile；
            # Edge 用同一份目录会把**上一次登录窗口那一页**原样恢复出来，
            # 用户看到的「已经登录的饼干列表」其实是上回留下的画面，
            # 罐里这时候只剩 PHPSESSID（见 MAINTENANCE.md 同日条目）。
            # 不说清这一句，用户只会更困惑：「不是说每次都开全新目录吗。」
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
        """启动进程先退了、窗口却留下来时，直接把那扇窗认下来（v0.17.4）。

        增加该步骤的原因是：运行环境 2026-10-18 现场，用户**只点了一次**「用浏览器
        登录」，16 秒里桌上起了 5 扇窗，最后接上的是第 5 扇。日志里前面每一扇
        都被判成「刚起来就退出了（退出码 0）」—— 但它们的窗口都活着、端口都
        答话（19:43:43 那句「逐窗=端口54725 browser-profile …」正是它们）。
        浏览器把页面交给真正承载窗口的那个进程、被 ``Popen`` 记下的启动进程先
        干净退出，这是 Edge/Chromium 的家常；而 ``_launch`` 只认「进程还活着」，
        于是换下一个候选目录再开一扇。候选表有五个，桌上就有五扇。

        判据只有一条：``chosen`` 的 ``DevToolsActivePort`` 是这次启动之后写的
        （或者启动前就有、现在还答话 —— 那是「交给已经开着的那扇」，同样该接），
        而且那个端口此刻真答话。认下来就把 port/ws 直接设好，和正常启动的
        收尾走同一条路。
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
                # 启动前没有端口文件、启动后也没有：这不是「交了棒」，是真没起来。
                # 立刻回 None，交给 outer 循环去报「刚起来就退出」—— 别为它白等八秒。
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
                        # 这扇窗不归项目 Popen 记的那个进程管（它已经退出、把窗口交了
                        # 出去），收尾只能按资料目录收 —— 和复用已打开的窗口同一条路。
                        self._attached = True
                        self._handoff_note = (
                            "启动进程把窗口交给了另一个进程、自己先退出了；"
                            "程序回头看见端口答话，直接认下这扇窗，没有再开第二扇。"
                        )
                        self._discard_stderr_log()
                        return self
                    if handed_over:
                        # 启动前那份端口文件没变、那个端口也不答话：说明它属于一扇
                        # 早就关掉的窗，这一趟并没有「交棒」成功，别为它白等宽限。
                        return None
            if time.monotonic() >= deadline:
                return None
            time.sleep(browser_login._POLL_INTERVAL)
        return None

    def _launch(self, chosen: Path) -> "LoginBrowser":
        """真正启一次浏览器（``chosen`` 这次要用的 profile 目录）。"""
        from .. import browser_login

        try:
            chosen.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            # 连目录都建不出来（父目录也写不进去）也算「这个 profile 用不了」，
            # 交给 start() 去换下一个备用目录。
            raise CdpError(f"浏览器资料目录用不了：{exc}") from exc
        if browser_login._is_our_profile_dir(chosen, self.profile) and chosen not in self._temp_dirs:
            # 备用候选有两个是程序创建的：建在系统临时目录下那个，以及建在配置目录下
            # 的 browser-profile-<PID>-<时间戳>（见 :func:`fallback_profile_dirs`）。
            # 两个都记进清单，收尾一起删 —— v0.13.38 之前只记 %TEMP% 那一族，配置目录
            # 下这一族就成了没人收的垃圾（实际运行环境 2026-10-01 留下过两个，5.6MB + 6.3MB）。
            # ``self.profile``（用户配置目录里那份持久的 browser-profile）永远不记：
            # :func:`_is_our_profile_dir` 认位置 + 认名字，它两条都不符合。那是用户
            # 下次还要用的登录状态，不能替他删。
            self._temp_dirs.append(chosen)
        port_file = chosen / "DevToolsActivePort"
        # v0.13.38：**不再**把端口文件删掉（v0.13.9 到 v0.13.37 是删的）。
        #
        # 当初的理由没错：上次崩溃留下的过期端口会让等待循环立刻「成功」，然后连到
        # 一个死端口。代价却一直没人看清 —— 要删的这个目录**可能正有一扇窗开着**：
        # ``self.profile``（配置目录那份持久资料目录）每一轮都在候选表里，哪一轮前面
        # 的目录都起不来、落到它头上时，这一删就删在了**还活着的那扇窗**头上。实际运行环境
        # 复现现象 现场正是如此：用户眼前那扇「饼干列表」窗硬刷新都还在登录态，可它
        # 自己的端口文件没了 ⇒ 端口普查永远探不到它 ⇒ 程序又开一扇新窗 ⇒ 同一时刻
        # 世上两个罐，用户在旧窗里登录、程序读新窗的空罐，怎么点「应用」都对不上。
        #
        # 现在的做法：先记下启动前的旧内容和旧时间戳，等待循环里只认「内容变了」或
        # 「时间戳变了」的那一份 —— 既不会认那个死端口，也不动任何别人的文件。
        try:
            stale_text: str | None = port_file.read_text(encoding="utf-8", errors="replace")
            stale_mtime: float | None = port_file.stat().st_mtime
        except OSError:
            stale_text, stale_mtime = None, None
        # v0.13.40：这次不再把浏览器的话一律丢进 DEVNULL —— 它「刚起来就退出」时，
        # 真正的原因（资料目录被锁、被安全软件拦下、参数被拒绝）就写在 stderr 上，
        # 丢掉等于把唯一的现场毁了，用户只能看到程序猜的那几句。改成写进一个临时
        # 日志，报错时把最后几行带上，起好了就把日志删掉。
        stderr_log: Path | None = browser_login._stderr_log_path()
        stderr_handle = None
        try:
            stderr_handle = open(stderr_log, "wb")
        except OSError:
            # 打不开（临时目录写不进去、安全软件不让写）就照旧丢弃：宁可没有这几行
            # 话，也不能因此让浏览器起不来。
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
                # GUI 程序里启动浏览器时别弹一个黑框（这个常量只在 Windows 上有）。
                creationflags=getattr(browser_login.subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            # 这一条**不经过 start() 的重试分支**（进程都没起来，换目录也白搭），
            # 所以此前建出来的临时目录要当场收掉，否则失败一次就在 %TEMP% 留一个空壳。
            if stderr_handle is not None:
                # 先松手再删（Windows 上文件自己开着是删不掉的）；finally 里那次
                # close() 重复关同一个句柄没关系。
                try:
                    stderr_handle.close()
                except OSError:  # pragma: no cover
                    pass
            self._discard_stderr_log()
            self.cleanup_temp_profile()
            raise CdpError(f"启动 {self.info.name} 失败：{exc}") from exc
        finally:
            if stderr_handle is not None:
                # 子进程已经拿到自己的那一份，父进程这份现在就该关：留着它，
                # 稍后读这个文件时（Windows 上）可能被自己挡住。
                try:
                    stderr_handle.close()
                except OSError:  # pragma: no cover —— 关不掉也拦不住什么
                    pass

        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                # v0.17.4：先看一眼「窗口是否被交给了一个已经起来的进程」——
                # 是的话这一扇就是好的，别当失败再开下一扇（实际运行环境 2026-10-18
                # 一次点击五扇窗，全是这条判错了）。
                adopted = self._adopt_a_window_that_outlived_the_launcher(
                    chosen, stale_text, stale_mtime
                )
                if adopted is not None:
                    return adopted
                # 先把真退出码抠出来再 stop()：stop() 会 terminate / taskkill，
                # 之后 returncode 就不是浏览器自己的死因了（实际运行中那句
                # 「刚起来就退出了（退出码 21）」里的 21 就是这么来的）。
                code = self.process.returncode
                message = (
                    f"{self.info.name} 刚起来就退出了（退出码 {code}）。"
                    "资料目录里的旧状态坏掉、或者被安全软件拦下时会这样；"
                    "程序会换一个干净目录、必要时再换一个浏览器重试。"
                )
                if code == 21:
                    # 实际运行中量到过的那个码：多半不是浏览器自己崩，而是它已经退出了
                    # 又被要求收尾（Windows ERROR_NOT_READY）。别让这句误导用户去猜。
                    message += "（这个码常常表示进程已经退出、收尾时才报出来，未必是崩溃原因。）"
                if code == 0 and stale_text is not None:
                    # v0.13.38 实际运行环境量到的另一种：目录启动前就有一扇窗开着（那份端口文件
                    # 是它留下的），第二个实例会把参数交给它、自己干干净净地退出（退出码
                    # 0，实测于 2026-10-04 的持久资料目录）。不点破的话，用户读到「刚起来
                    # 就退出了」只会往「资料目录坏了」猜，而这里的原因恰好相反：这一份
                    # **正被用着**。这一条也正好接上「地上两个罐」那个现场。
                    message += (
                        "（这份目录启动前就有一扇窗开着、留着端口文件；浏览器遇到这种"
                        "情况通常把要开的页面交给那一扇、自己就退出了，这一条多半如此。）"
                    )
                tail = self._stderr_tail_note()
                if tail:
                    # v0.13.40：把浏览器自己的原话接在后面 —— 上面那几句是程序的推测，
                    # 这一句是当事人说的，实际运行中「起不来」的谜底十次有九次在这里。
                    message += f"（浏览器自己最后几行话：{tail}）"
                self.stop()
                raise CdpError(message)
            if port_file.exists():
                try:
                    text = port_file.read_text(encoding="utf-8", errors="replace")
                    text_mtime = port_file.stat().st_mtime
                except OSError:  # pragma: no cover —— 探测和读之间它被删了
                    text, text_mtime = "", 0.0
                # v0.13.38：只认这次启动**之后**写出来的那一份（见上面那段说明）。旧的
                # 那份原样留在盘上 —— 它属于另一扇还开着的窗，该由 _try_attach_live 去接，
                # 而不是拿它的端口号去连一个可能已经死掉的端口。
                if not browser_login._port_file_fresh(text, text_mtime, stale_text, stale_mtime):
                    time.sleep(browser_login._POLL_INTERVAL)
                    continue
                try:
                    # 文件刚建好时可能只写了一半，读到半截就当还没好，继续等。
                    self.port, self.ws_path = browser_login._parse_devtools_file(text)
                except CdpError:
                    self.port, self.ws_path = 0, ""
                if self.port:
                    if chosen == self.profile:
                        # v0.13.41：这份持久资料目录又起来了，之前记的「连着几次不行」
                        # 一笔勾销 —— 账必须跟着**最近**的事实走，不能攒旧账。
                        browser_login._clear_dead_profile_strikes(chosen)
                    self.browser_ws_url = f"ws://127.0.0.1:{self.port}{self.ws_path}"
                    self._profile_note = self._profile_note_for(chosen)
                    # 起好了，浏览器 stderr 那几行就用不上了（v0.13.40）。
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
        """拼出 CDP 的 HTTP 地址（``/json/list``、``/json/version`` 都在它下面）。"""
        if not self.port:
            raise CdpError("浏览器还没启动，调试端口未知。")
        return f"http://127.0.0.1:{self.port}/{path.lstrip('/')}"

    def _discard_stderr_log(self) -> None:
        """删掉这次启动给浏览器留的 stderr 日志（v0.13.40）。

        读完了就不留垃圾；删不掉（浏览器还没松手）也不抛 —— 它只是 %TEMP% 里一个
        几 KB 的小文件。
        """
        path, self._stderr_log = self._stderr_log, None
        if path is None:
            return
        try:
            path.unlink()
        except OSError:
            pass

    def _stderr_tail_note(self) -> str:
        """浏览器自己最后那几行话（读的同时就把日志删了）；读不到回空串。"""
        from .. import browser_login

        path = self._stderr_log
        if path is None:
            return ""
        note = browser_login._read_stderr_tail(path)
        self._discard_stderr_log()
        return note

    def stop(self) -> None:
        """关掉浏览器。已经关掉了、或者它不肯走，都不抛异常。"""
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
            # v0.17.3：已复用的窗口口不是项目 Popen 出来的（``process`` 是 None），只终结
            # process 收不到它。实际运行中「程序退了、Edge 还开着」留下 598 MB 孤儿窗
            # 那一族就是这么来的 —— 按资料目录把进程收掉，尽力而为。
            browser_login.kill_profile_processes(self._profile)
            self._attached = False
        # 临时资料目录**建出来过就一定要收掉**（不管这次起没起来）：失败尝试也会在里面
        # 落下一二十个文件，实际运行中量到「一连失败几次，%TEMP% 里就攒一堆空壳」。
        self._discard_stderr_log()
        self.cleanup_temp_profile()

    def cleanup_temp_profile(self) -> bool:
        """删掉这次启动时**升级辅助进程自己建**的资料目录（见 :func:`fresh_profile_dir`）。

        清单见 :attr:`_temp_dirs`：``%TEMP%`` 下的临时目录，以及 v0.13.39 起一并记进来的
        配置目录下那族备用目录（``browser-profile-<PID>-<时间戳>``，见
        :func:`_is_our_profile_dir`）。用户自己那份持久的 ``browser-profile`` 永远不在
        清单里 —— 那是他下次还要用的登录状态。

        这些目录一次登录就是几十上百 MB，不能留着攒。正常关窗时浏览器已经退出，
        直接删；删不掉（浏览器还没走干净、文件句柄没松）就每 0.25 秒再试，
        总共给 :data:`TEMP_PROFILE_WAIT` 秒，**删掉就立刻返回**，不白等。

        动手之前**先问一次端口**：端口还答话的目录一律不动（v0.13.41 起）—— 那说明
        里面那扇窗还活着，删它等于把用户正开着的那扇窗连同资料一起带走（复现现象 那一类
        事故）。这种目录会留在 :attr:`_temp_dirs` 里，下次收尾接着问。

        清的是 :attr:`_temp_dirs` 这张清单 —— 换浏览器时每个浏览器各拿一个新目录，
        所以可能不止一个。**清单只增不减**（删过的路径也留着）：实际运行中量到过
        「删掉之后那个路径又被下一次尝试重新建出来」，删一次就把路径忘掉的话，
        那一个就永远没人管了。删不掉的同样留在清单里，下次收尾接着试。

        这里**不改名留记号**（``updater`` 那套是给升级用的）：临时目录本来就在
        系统的临时目录里，坏掉也不会挡着下一次登录 —— 下一次用的是**新的**名字。

        没用到临时目录时什么也不做，返回 False。
        """
        from .. import browser_login

        targets = list(self._temp_dirs)
        if self.temp_profile is not None and self.temp_profile not in targets:
            targets.append(self.temp_profile)
        self.temp_profile = None
        if not targets:
            # 没用上临时目录（比如 ``_fresh_candidate`` 拿不到临时目录，退回现场目录）。
            return False
        deleted = False
        for profile in targets:
            if not profile.exists():
                # 目录本来就不在（已经删干净了，或者还没被建出来）：跳过。
                continue
            if browser_login._profile_in_use(profile):
                # 端口还答话：里面那扇窗**还活着**（不是项目这次没退干净，而是真有一扇窗
                # 正用着它）。这种目录一个字节都不许动 —— 删它会把用户正开着的那扇窗连同
                # 资料一起带走，正是 复现现象 那一类「程序动了别人还在用的资料目录」的事故。
                # 宁可漏一个目录在临时目录里（下次收尾还会问一次端口），也不能动还开着的窗。
                if profile not in self._temp_dirs:
                    self._temp_dirs.append(profile)
                continue
            if browser_login._IS_WINDOWS:
                # 浏览器可能还没走干净（或者上一次留下的实例还开着这个目录），
                # 先把「命令行里带这个目录」的进程收掉，再删成功率才高。
                #
                # **这一步放后台线程**：它要起一个 powershell 去查进程表，实际运行中量到
                # 几百毫秒，在安全软件拦着的时候还会更久 —— 界面层是在主线程里调
                # stop() 的，让它等一个 powershell 会把窗口卡住。真正的删除在下面
                # 主线程里做（每 0.25 秒一次），两边同时进行，通常第一轮就删掉了。
                try:
                    threading.Thread(
                        target=browser_login._kill_processes_using_profile,
                        args=(profile,),
                        name="xdao-kill-profile-processes",
                        daemon=True,
                    ).start()
                except RuntimeError:  # pragma: no cover —— 起不了线程就算了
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
