<h1 align="center">X岛串导出工具</h1>
<p align="center">把 X 岛长串和 B 岛公开串存到本地，离线也能看图、读回复、查引用。</p>
<p align="center">
  <a href="https://github.com/XiaoFeng7418/xdao-export/actions/workflows/tests.yml"><img alt="Tests" src="https://github.com/XiaoFeng7418/xdao-export/actions/workflows/tests.yml/badge.svg"></a>
  <a href="https://github.com/XiaoFeng7418/xdao-export/releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/XiaoFeng7418/xdao-export"></a>
  <a href="LICENSE"><img alt="MIT" src="https://img.shields.io/github/license/XiaoFeng7418/xdao-export"></a>
</p>
<p align="center">
  <a href="https://github.com/XiaoFeng7418/xdao-export/releases/latest"><b>下载 Windows 免安装包</b></a> · <a href="docs/USAGE.md">使用指南</a> · <a href="CHANGELOG.md">更新记录</a> · <a href="https://github.com/XiaoFeng7418/xdao-export/issues">反馈问题</a><br>
  <b>简体中文</b> · <a href="README.en.md">English</a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshot-dark.png">
  <img src="docs/screenshot.png" alt="浅色或深色的 WebView2 工作区，左侧选择格式，右侧预览楼层与引用" width="100%">
</picture>

Windows 桌面版实机截图，串内容为演示数据。[桌面版指南](docs/desktop.md) · [浅色](docs/screenshot.png) · [深色](docs/screenshot-dark.png)

最新版 **v0.27.1** 修复[中途取消后的缓存续传与网络重试间隔](docs/releases/RELEASE_NOTES_v0.27.1.md)，继续支持导出到指定楼层或回复号后停止。Windows 默认打开 WebView2 工作区，缺少 WebView2 Runtime 时自动打开经典版。也可在经典版设置中选择[启动时优先打开经典版](docs/desktop.md#打开工作区)。

## 三步导出第一串

1. **核对并解压**　使用与版本匹配的压缩包和校验文件。本版的两个附件为 `xdao-export-v0.27.1-win64.zip` 和 `xdao-export-v0.27.1-win64.zip.sha256`。核对后解压至可写目录，保留相邻的 `_internal` 文件夹，双击 `xdao-export.exe`。
2. **粘贴地址**　每行一个 X 岛（nmbxd1.com）或 B 岛（bog.ac）公开串网址。纯串号默认走 X 岛。B 岛公开串免登录。要登录 X 岛，点工作区顶部的「登录 X 岛」即可打开原生登录窗口，清单和选项都会保留。经典版请点「登录 / 设置饼干」。
3. **选择格式和目录**　WebView2 工作区可点「预览」查看范围内第一串的首页文字。选 HTML 内嵌图片可把正文和图片存进同一个文件。点「开始导出」或在清单里按 `Ctrl+Enter`，在右侧查看进度和日志。

**长串只导出了一部分时**，先查日志和导出报告。程序会检查旧缓存中的重复页并重新抓取。补抓后仍缺页时，新写出的文件名带「（未完整）」，保留已有的正常成品。程序与日常浏览器各自登录。请在程序内确认登录，检查截止位置和页数上限，保留缓存、关闭「跳过已有」重试。[查看恢复步骤](docs/USAGE.md#长串只导出了一部分)。

当前发布包未签名。下载前请确认来源。勾选「记住登录状态」会在本机**明文保存**登录饼干。

<details>
<summary>如何核对 SHA256 和签名状态</summary>

将压缩包和校验文件放在同一目录。以下命令以 v0.27.1 为例，其他版本请替换文件名。

```powershell
Get-FileHash .\xdao-export-v0.27.1-win64.zip -Algorithm SHA256
Get-Content .\xdao-export-v0.27.1-win64.zip.sha256
```

比较两处的 SHA256 摘要。相同表示压缩包与校验文件一致。如果两个文件一起被替换，摘要也可能相同，请另行确认来源。

**代码签名状态（Code signing policy）**

当前发布包未进行代码签名，Windows 可能显示「未知发布者」或 SmartScreen 警告。请从官方 Releases 页面下载，并使用同名 `.sha256` 文件校验完整性。GitHub Actions + SignPath 相关配置仅作历史归档保留，流程尚未启用，当前无启用计划。详见[签名状态与发布完整性](docs/SIGNING.md)。

</details>

<details>
<summary>登录方式、支持的浏览器与独立资料目录</summary>

登录使用由本程序管理的独立浏览器资料目录，不读取日常浏览器的资料目录；通常新建临时窗口，也可能复用本程序已有窗口或备用资料目录并保留站点登录状态。验证码仍需自行完成。浏览器登录与 PDF 导出支持 Edge、Chrome、Chromium 和 Brave，不支持 Firefox。找不到兼容浏览器时，可使用粘贴 Cookie 或账号密码登录。

</details>

## 按用途选择导出方式

| 想做什么 | 推荐方式 | 需要留意 |
| --- | --- | --- |
| 在电脑上离线读 | HTML 内嵌图片或独立图片目录 | 点击引用跳到本串收录的楼层。保留发言饼干与 PO 标记，支持明暗切换和灯箱浏览 |
| 用阅读器或打印 | EPUB 或 PDF | EPUB 每串一本。PDF 需要本机 Chromium 浏览器。打印失败时回退到 HTML，仍遵守跳过已有成品的设置 |
| 整理资料 | Markdown 或 TXT，按 PO、饼干或范围筛选 | 可自定义文件名。HTML、PDF、Markdown 和 TXT 支持多串合并 |
| 继续上次任务 | 缓存页面与图片，增量更新 | 支持失败项重跑和跳过已有成品；同一批内的同名串分开保存 |
| 跟进连载 | 定时检查、自动导出、桌面通知 | 监控列表可导入和导出。默认每 5 分钟检查一次 |

[格式与图片模式](docs/USAGE.md#格式与图片模式) · [隐私说明](docs/PRIVACY.md) · [文档导航](docs/README.md)

## 从源码运行

**Windows 新界面**需要 Python 3.11+ 和系统 WebView2 Runtime。建议在独立虚拟环境安装桌面依赖。双界面免安装包已包含 Python 和这些依赖。

```powershell
python -m pip install -r requirements/desktop.txt
python main.py
```

- 点「预览」才会读取首页文字，不下载附件。填了截止串号时，按清单顺序读取第一条不超过上限的串。可以按 PO 或作者筛选，点右上角展开专注阅读。按 `Ctrl+Enter` 开始导出。
- [导出到某一楼就停止](docs/USAGE.md#导出到某一楼就停止)时，打开工作区「高级选项」或经典版「筛选与范围」。在「截止楼层」填 `120`，或在「截止回复号」填 `No.50577215`。主帖算第 1 楼，导出包含截止楼。
- 要设置代理、运行自检或检查更新，请先复制未提交的清单，再点「设置 → 切换到经典版」。两个界面共用已保存的配置。
- 想让程序下次直接打开经典版，在经典版「设置」底部勾选「启动时优先打开经典版」并保存。取消勾选可恢复默认。显式指定 `XDAO_UI=tk` 或 `XDAO_UI=webview` 时优先使用指定界面。
- 查看经典版实机截图 [浅色](docs/classic.png) · [深色](docs/classic-dark.png)
- **CLI 和经典版**继续支持 Python 3.10+，只用标准库。经典版需要 tkinter。运行 `python main.py` 时如桌面组件不可用会自动回退，也可在 PowerShell 中先设 `$env:XDAO_UI = 'tk'`。

<details>
<summary>命令行示例、批量导出、监控与离线自检</summary>

命令行可用于批量导出和长期监控；纯数字或 X 岛网址默认走 X 岛，B 岛公开串可用 `https://bog.ac/t/7001234`；示例使用官方测试串 `50000001`：

```powershell
python main.py 50000001 -f html -o exports
python main.py 50000001 --scope po -f markdown -o exports
python main.py 50000001 --until-floor 120
python main.py 50000001 --until-post No.50577215
python main.py 50000001 --watch --interval 600 -f html
python main.py https://bog.ac/t/7001234 --site auto -f html -o exports
python main.py --selftest --offline
python main.py --help
```

免安装版可将 `python main.py` 换成 `xdao-export.exe`。完整参数、图片目录模式、PDF 设置、监控备份与排错都在[使用指南](docs/USAGE.md)。

</details>

<details>
<summary>隐私、请求频率与使用边界</summary>

- WebView2 和经典版均可取消勾选「记住登录状态」。此次登录只在当前工作区生效，关闭后失效，不覆盖之前保存的饼干。勾选后，两种界面和命令行可共用保存的饼干。独立浏览器资料目录仍可能保留站点登录状态。
- 本机配置中的饼干**未加密**。程序不保存明文账号密码。不要共享配置目录，也不要把 Cookie、账号或私人串内容贴进 issue。
- 无遥测、广告或崩溃上报。Cookie 仅发送至站内；联网用于站点登录、读取内容和图片，以及 GitHub 版本检查与主动升级下载。导出处理在本机完成。[隐私说明](docs/PRIVACY.md)。
- `--offline` 用于离线自检，不是全局阻止联网的开关。
- 默认请求间隔 0.08 秒、失败最多重试 2 次并遵从服务端 `Retry-After`；监控默认每 5 分钟检查一次。请保持合理频率，勿批量滥抓或绕过限流。
- 请遵守[岛规](https://www.nmbxd.com/t/50000001)、[官方使用指南](https://www.nmbxd.com/t/50577215)与[官方免责声明](https://www.nmbxd.com/t/11689471)，仅导出有权查看的内容，用于合法的个人阅读与备份。

</details>

## 参与开发

[贡献指南](CONTRIBUTING.md) · [安全反馈](SECURITY.md) · [维护规范](MAINTENANCE.md) · [项目技术说明](HANDOFF.md)

<details>
<summary>目录结构与本地测试</summary>

```text
main.py       图形界面与命令行入口
xdao/         网络、缓存、监控、导出器与经典 Tk 界面
xdao/desktop/ Windows 宿主、设置校验与后台任务
xdao/web/     HTML、CSS、JavaScript、SVG 与隔离阅读预览
docs/         使用指南、发布说明与审计资产
tools/        构建、截图、仓库检查与维护工具
tests/        4695 个离线单元测试（4683 通过，另 12 项默认跳过）
```

用例总数由 `pytest --collect-only` 收集，并由文档事实守卫核验；真机、权限及打包产物用例仅在满足各自明确条件时跳过。无显示环境需显式声明无头模式，额外跳过 Tk 用例，不能视作已验证界面。开发检查（pytest / Ruff 仅为开发工具）：

```powershell
python -m pytest -q -rs
python -m ruff check .
```

测试使用假接口与隔离配置，无需真实账号；产物留在 `.test-artifacts/`。修改前请先读维护规范，保持 CLI、配置与导出格式兼容。

</details>

## 开源协议与版权

**MIT License** · Copyright (c) 2026 XiaoFeng7418。允许免费使用、修改和分发，包括商业用途，须保留版权与许可声明。全文见 [`LICENSE`](LICENSE)，免安装包内为 `LICENSE.txt`。

<details>
<summary>随包第三方许可证索引与致谢</summary>

打包版包含 Python（PSF）、Tcl/Tk（BSD 风格）、PyInstaller（GPL 与 bootloader exception）和 OpenSSL（Apache-2.0），本项目的 MIT 许可不替代它们的上游许可。`THIRD_PARTY_LICENSES/` 原样保留构建环境的 `Python-LICENSE.txt`、`PyInstaller-COPYING.txt`，以及精确匹配版本的官方 `OpenSSL-LICENSE.txt` 与版权说明 `OpenSSL-README.md`；原有 Tcl/Tk 许可继续随包保留。索引 `README.txt` 记录实际版本、来源和 SHA256；未备有对应 OpenSSL 原文的构建会明确标注 `MISSING`，请在分发前核对该索引。双界面构建还收录 pywebview、pythonnet、WebView2 SDK 等依赖的许可，使用系统提供的 WebView2 Runtime。数据与内容归 X 岛、B 岛平台及原作者所有。感谢 Python、Tcl/Tk、PyInstaller、Rcrwrate/Xdnmb_downer 及所有贡献者。

</details>

## 免责声明

<details>
<summary>使用责任与权利反馈</summary>

本工具为独立开发的**非官方**项目，与 X 岛及其运营方不存在隶属、合作、赞助或授权关系。软件按「现状」提供，不作可用性、准确性或特定用途的担保；在适用法律允许的范围内，不对使用或无法使用软件所产生的损失承担责任。

导出内容的版权与隐私权属于各自权利人；请勿侵犯他人权利，勿用于骚扰、跟踪或违法活动。权利主张与问题反馈可通过[仓库 issue](https://github.com/XiaoFeng7418/xdao-export/issues)提交，请先移除凭据及私人内容。

</details>
