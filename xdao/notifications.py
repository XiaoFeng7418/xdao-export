"""监控更新时发送桌面通知。

Windows 通过 PowerShell 调用 WinRT。命令不可用或返回失败时改用提示音。
macOS 使用 osascript，Linux 使用 notify-send。外部命令均设有超时。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .appinfo import PRODUCT_NAME

APP_TITLE = PRODUCT_NAME

# 使用 -EncodedCommand 避免命令行解析时再次处理 XML 中的引号。
_PS_TEMPLATE = """[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null;
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument;
$xml.LoadXml({xml});
$toast = New-Object Windows.UI.Notifications.ToastNotification $xml;
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier({app_id}).Show($toast);
"""

# 使用系统已注册的 PowerShell AppUserModelID，无需为应用单独创建开始菜单快捷方式。
SENTINEL_AUMID = (
    r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
)


@dataclass
class Notifier:
    """同一通知键的两次发送尝试至少间隔 min_interval 秒。"""

    enabled: bool = True
    app_id: str = SENTINEL_AUMID
    app_title: str = APP_TITLE
    min_interval: float = 900.0
    runner: object | None = None
    platform: str | None = None
    beep: object | None = None
    _last: dict[str, float] = field(default_factory=dict, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def should_notify(self, key: str) -> bool:
        """检查指定键的发送间隔，允许发送时立即记录时间。"""
        now = time.time()
        with self._lock:
            previous = self._last.get(key)
            if previous is not None and (now - previous) < self.min_interval:
                return False
            self._last[key] = now
            return True

    def reset(self) -> None:
        with self._lock:
            self._last.clear()

    @property
    def _platform(self) -> str:
        return self.platform or sys.platform

    def available(self) -> bool:
        """检查是否启用通知且平台命令可用，不更新节流计时。"""
        if not self.enabled:
            return False
        plat = self._platform
        if plat.startswith("win"):
            return shutil.which("powershell") is not None or shutil.which("pwsh") is not None
        if plat == "darwin":
            return shutil.which("osascript") is not None
        return shutil.which("notify-send") is not None

    def notify(self, title: str, message: str, *, key: str | None = None) -> bool:
        """尝试发送通知。通知关闭、触发节流或发送失败时返回 False。"""
        if not self.enabled:
            return False
        if key is not None and not self.should_notify(key):
            return False

        plat = self._platform
        try:
            if plat.startswith("win"):
                if self._notify_windows(title, message):
                    # 弹窗已发出，附加提示音失败不影响发送结果。
                    try:
                        self._play_beep()
                    except Exception:  # noqa: BLE001
                        pass
                    return True
                return self._play_beep()
            if plat == "darwin":
                return self._notify_macos(title, message)
            return self._notify_linux(title, message)
        except Exception:  # noqa: BLE001 —— 通知失败绝不能影响导出
            return False

    def _call(self, argv: list[str], timeout: float = 20.0) -> bool:
        runner = self.runner
        if runner is not None:
            return bool(runner(argv, timeout))
        completed = subprocess.run(
            argv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        return completed.returncode == 0

    def _notify_windows(self, title: str, message: str) -> bool:
        power = shutil.which("powershell") or shutil.which("pwsh")
        if not power:
            return False
        script = _PS_TEMPLATE.format(
            xml=_ps_quote(toast_xml(f"{self.app_title}：{title}", message)),
            app_id=_ps_quote(self.app_id),
        )
        encoded = _encode_command(script)
        return self._call(
            [
                power,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-EncodedCommand",
                encoded,
            ]
        )

    def _play_beep(self) -> bool:
        beep = self.beep
        if beep is not None:
            return bool(beep())
        try:
            import winsound

            winsound.MessageBeep()
            return True
        except Exception:  # noqa: BLE001
            return False

    def _notify_macos(self, title: str, message: str) -> bool:
        if not shutil.which("osascript"):
            return False
        script = f'display notification {_applescript_quote(message)} with title {_applescript_quote(title)}'
        return self._call(["osascript", "-e", script])

    def _notify_linux(self, title: str, message: str) -> bool:
        if not shutil.which("notify-send"):
            return False
        return self._call(["notify-send", title, message])


def toast_xml(title: str, message: str) -> str:
    """转义标题和正文，生成 Toast 的 XML。"""
    return (
        "<toast><visual><binding template=\"ToastGeneric\">"
        f"<text>{_xml_escape(title)}</text>"
        f"<text>{_xml_escape(message)}</text>"
        "</binding></visual></toast>"
    )


def _xml_escape(text: str) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _ps_quote(text: str) -> str:
    """生成 PowerShell 单引号字符串，内部单引号重复一次。"""
    return "'" + str(text).replace("'", "''") + "'"


def _applescript_quote(text: str) -> str:
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _encode_command(script: str) -> str:
    import base64

    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def message_for(thread_label: str, new_posts: int, total: int, exported: Path | None) -> str:
    """生成监控通知，兼容只传入串号的调用方。"""
    if not thread_label.startswith(("No.", "B岛 ")):
        thread_label = f"No.{thread_label}"
    if new_posts > 0:
        head = f"{thread_label} 新增 {new_posts} 楼（共 {total} 楼）"
    else:
        head = f"{thread_label} 有更新（共 {total} 楼）"
    if exported is not None:
        return f"{head}\n已保存：{Path(exported).name}"
    return head
