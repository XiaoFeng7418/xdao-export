"""通知、打包脚本和更新检查共用的产品信息与文件命名约定。

构建脚本也会导入本模块，避免引入 GUI 及其他运行时依赖。
"""

from __future__ import annotations

from pathlib import Path

from . import __version__

#: 通知标题和 Windows 可执行文件的 ProductName。
PRODUCT_NAME = "X岛串导出工具"

#: 窗口探测脚本按此标题识别主窗口。
WINDOW_TITLE = "X岛串导出"

#: 更新检查、发布和 CI 工具使用的 GitHub 仓库名（``owner/name``）。
GITHUB_REPO = "XiaoFeng7418/xdao-export"

#: 检查更新和下载升级包使用同一版本标识与仓库地址。
USER_AGENT = f"xdao-export/{__version__} (+https://github.com/{GITHUB_REPO})"

#: 升级包和解压目录的名称前缀，后接版本号。
PAYLOAD_PREFIX = "xdao-export-v"

#: 目录名和发布附件名共用的平台标记。
PLATFORM_TAG = "-win64"

#: 升级后重新启动的可执行文件名。
LAUNCHER_NAME = "xdao-export.exe"

#: 校验文件的后缀，附加在完整附件名之后。
SIDECAR_SUFFIX = ".sha256"

#: 版本号由 ``xdao/__init__.py`` 定义。
VERSION = __version__


def version() -> str:
    """返回当前程序的版本号 ``xdao.__version__``。"""
    return VERSION


def payload_root_name(version: str) -> str:
    """升级包的外层目录名，例如 ``xdao-export-v0.13.48``。"""
    return f"{PAYLOAD_PREFIX}{version}"


def payload_dir_name(version: str) -> str:
    """返回 ZIP 内的顶层目录名，例如 ``xdao-export-v0.13.48-win64``。"""
    return f"{PAYLOAD_PREFIX}{version}{PLATFORM_TAG}"


def asset_name(version: str) -> str:
    """返回发布附件名，例如 ``xdao-export-v0.13.48-win64.zip``。"""
    return payload_dir_name(version) + ".zip"


def read_version(repo: Path) -> str:
    """从指定仓库的 ``xdao/__init__.py`` 读取版本号，无需导入目标包。

    文件中缺少 ``__version__`` 时抛出 :class:`SystemExit` 中止打包。
    """
    init = Path(repo) / "xdao" / "__init__.py"
    for line in init.read_text(encoding="utf-8").splitlines():
        if line.startswith("__version__"):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise SystemExit("xdao/__init__.py 里找不到 __version__")
