# 贡献指南

欢迎提交可复现的问题、改进建议、文档与补丁。项目按需维护，重点是稳定导出、离线阅读和个人备份。反馈前可查看[使用指南](docs/USAGE.md)和[更新记录](CHANGELOG.md)。涉及隐私的情况请走[安全反馈](SECURITY.md)。

## 本地准备

使用 Python 3.10 或更高版本。CLI 和经典 Tk 界面无需第三方 Python 包。Windows 新界面使用 Python 3.11+ 与系统 WebView2，按[桌面版指南](docs/desktop.md)安装可选依赖。开发工具版本与 [CI](.github/workflows/tests.yml) 对齐。

```powershell
python -m pip install pytest==9.2.0 ruff==0.17.5
python main.py --selftest --offline
python -m pytest -q -rs
python -m ruff check .
python tools/repo_check.py
```

开发时可先指定受影响的测试文件。用例使用隔离配置与测试替身，不要在日志、截图和提交中带入真实账号或私人内容。无显示设备的环境可以显式设置 `XDAO_HEADLESS=1`，需要在 Windows 补验 Tk。不要在 Windows CI 声明无头来跳过界面失败。改动 WebView2 界面时另跑 `python tools/desktop_shot.py`，该工具使用临时配置和离线演示数据。

## 提交前

1. 先读[维护规范](MAINTENANCE.md)和[技术说明](HANDOFF.md)。在独立分支上聚焦一个问题，保持 CLI、配置、导出格式和旧导入路径兼容。
2. 用例覆盖旧行为及新增边界。界面修改核对 940×680 与 1024×768、深浅主题和键盘焦点。导出修改请验证离线页面与打印结果。
3. 改变测试数时用 `python -m pytest --collect-only -q` 核对 `HANDOFF.md` 与中文首页。发布说明放在 `docs/releases/`，按版本倒序补充索引。
4. 查看 `git status -sb` 与暂存差异，排除日志、缓存、构建包和个人设置。PR 写明复现方式、测试结果、跳过原因及兼容性影响。

## 报告问题

使用仓库的 Bug 表单，附版本、系统、操作步骤、预期结果及脱敏日志。首次验证可用官方测试串 `50000001`。请遵守站点规则与请求间隔。
