# 文档导航 · Documentation

[简体中文首页](../README.md) · [English overview](../README.en.md) · [下载免安装包](https://github.com/XiaoFeng7418/xdao-export/releases/latest)

首次使用从[使用指南](USAGE.md)开始；英文功能、下载与隐私摘要见 [English README](../README.en.md)。详细使用与维护文档目前以中文为主。

## 使用与信任

| 文档 | 内容 |
| --- | --- |
| [Windows 桌面版](desktop.md) | 界面启动偏好、工作区原生登录、经典版快捷键与双界面构建 |
| [使用指南](USAGE.md) | 登录、格式与图片模式、CLI 参数、监控、缓存和排错 |
| [隐私说明 · Privacy policy](PRIVACY.md) | 中英文隐私说明、Cookie 保存及联网边界 |
| [代码签名现状](SIGNING.md) | 当前未签名状态、完整性校验和历史流程 |
| [MIT License](../LICENSE) | 项目许可与版权 |

界面预览：[浅色模式](screenshot.png) · [深色模式](screenshot-dark.png)。两张图均来自 Windows 桌面版的真实 WebView2 窗口，使用虚构串内容与演示配置。

## 版本与维护记录

- [更新记录](../CHANGELOG.md) · [贡献指南](../CONTRIBUTING.md) · [安全反馈](../SECURITY.md)
- [v0.27.1 发布说明](releases/RELEASE_NOTES_v0.27.1.md)介绍取消后继续导出与网络重试修复。
- [v0.27.0 发布说明](releases/RELEASE_NOTES_v0.27.0.md)介绍如何导出到指定楼层或回复号。
- [v0.26.1 发布说明](releases/RELEASE_NOTES_v0.26.1.md)介绍长串导出进度和工作区取消操作。
- [v0.26.0 发布说明](releases/RELEASE_NOTES_v0.26.0.md)介绍长串缺页处理、经典版界面和工作区登录。
- [v0.25.11 发布说明](releases/RELEASE_NOTES_v0.25.11.md)介绍同批重名文件保护与续跑。
- [v0.23.0 发布说明](releases/RELEASE_NOTES_v0.23.0.md)：历史版本的界面与文件名修复记录。
- [官方发布](https://github.com/XiaoFeng7418/xdao-export/releases)：当前免安装包；历史变更说明见[历史归档](releases/)。
- [维护规范](../MAINTENANCE.md)：架构、界面设计系统、公开材料约定、测试与发布护栏。
- [项目技术说明](../HANDOFF.md)：功能边界、模块职责、完整测试清单。

## 既有审计资产

以下报告记录历史观察，属于审计参考资料；使用前应复核当前实现和维护记录。

| 报告 | 范围 |
| --- | --- |
| [01 安全审计](backlog/01-security-audit.md) | 命令、路径、压缩包、Cookie 与线程生命周期 |
| [02 导出格式矩阵](backlog/02-export-format-matrix.md) | 五种格式、图片模式与边界内容 |
| [03 失败模式](backlog/03-failure-modes.md) | 网络异常、写盘失败、取消与输入边界 |
| [04 依赖边界](backlog/04-dependency-boundary.md) | 标准库、Tk、浏览器、打包与第三方许可 |
| [05 配置兼容](backlog/05-config-backward-compat.md) | 旧配置、未知键、枚举与文件名模板 |
| [06 首次使用](backlog/06-first-use-walkthrough.md) | 下载、启动、登录与首次导出的卡点 |
| [07 CI 评估](backlog/07-ci-assessment.md) | 当时的自动检查、构建与仓库设置 |

## 工程工具放在哪里

| 路径 | 用途 |
| --- | --- |
| [`tools/desktop_shot.py`](../tools/desktop_shot.py) | WebView2 离线交互、预览隔离与明暗截图 |
| [`tools/desktop_probe.py`](../tools/desktop_probe.py) | 测量源码或解压后 EXE 的窗口可见与前端就绪耗时 |
| [`tools/gui_shot.py`](../tools/gui_shot.py) | 经典 Tk 主窗口截图 |
| [`tools/build_zip.py`](../tools/build_zip.py) | 构建免安装包并生成 SHA256 附件 |
| [`tools/repo_check.py`](../tools/repo_check.py) | 默认离线检查本地提交与版本材料，传 `--repo` 需网络与认证 |
| [`tools/clean_scratch.py`](../tools/clean_scratch.py) | 检查/清理测试残留，先使用 `--dry-run` 阅读目标 |
| [`诊断写入.ps1`](../诊断写入.ps1) / [`双击入口`](../诊断写入-双击运行.cmd) | 随包写入诊断工具，保留在根目录以维持打包引用 |
| [`.github/`](../.github/) | CI 工作流、issue 表单与 PR 模板 |

诊断脚本保留在仓库根目录。使用工程工具前请阅读各脚本的参数说明。
