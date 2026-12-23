# Windows 桌面版

[返回首页](../README.md) · [使用指南](USAGE.md) · [隐私说明](PRIVACY.md)

[v0.25.11 免安装包](releases/RELEASE_NOTES_v0.25.11.md)包含 WebView2 工作区和经典 Tk 界面。默认优先打开 WebView2 工作区。两种界面和 CLI 共用配置、站点适配器、缓存和导出器。

## 打开工作区

双界面免安装包使用本机 Microsoft Edge WebView2 Runtime。保留同目录的 `_internal`，双击 `xdao-export.exe` 即可。无需另装 Python，也无需启动网页服务器。

从源码启动时，在 Windows x64 的 Python 3.11+ 虚拟环境中运行以下命令。桌面构建和 CI 使用 Python 3.13。

```powershell
python -m pip install -r requirements/desktop.txt
python -m pip check
python main.py
```

想在下次启动时直接进入经典版，先点「设置 → 切换到经典版」，再打开经典版「设置」，勾选底部的「启动时优先打开经典版」并保存。取消勾选并保存可恢复默认。指定 `XDAO_UI=tk` 或 `XDAO_UI=webview` 会覆盖这项偏好，不会改写保存的设置。

| `XDAO_UI` | 无串号启动时的行为 |
| --- | --- |
| `auto` 或未设置 | 勾选经典版偏好时打开 Tk。否则 Windows 且 Python 3.11+ 优先打开 WebView2，组件缺失或初始化失败时回退 Tk。其他平台与 Python 3.10 使用 Tk |
| `tk` | 直接打开经典版，需要可用的 tkinter 与显示环境 |
| `webview` | 仅尝试 WebView2，失败时显示原因并返回非零退出码 |

排查时可在 PowerShell 中执行 `$env:XDAO_UI = 'webview'`，然后运行 `python main.py`。确认已安装桌面依赖和系统 WebView2 Runtime。用 `Remove-Item Env:XDAO_UI` 恢复按保存的偏好启动。CLI 不受此选项影响，核心与经典 Tk 界面无需安装桌面依赖。

## 从预览到导出

1. 每行粘贴一个串号或网址，或从文本文件导入。点「预览」才会按当前登录状态读取截止范围内第一串的第一页。按 PO 或作者筛选后，最多显示 30 楼，每楼最多 4000 字。超过 30 楼会提示本页符合条件的总数。图片只显示数量。
2. 例如清单依次是 1002、1001、1000，截止串号填 1001，则预览 1001，导出 1001 和 1000。修改截止值后请重新点「预览」。在阅读预览右上角展开专注阅读，按 `Esc` 收起。侧栏可以切换深浅色，设置中还可选择跟随系统。
3. 选择 HTML、PDF、EPUB、TXT 或 Markdown，选好图片模式和目录。高级选项可设页数、截止串号、作者、文件名模板、缓存与合并。按 `Ctrl+Enter` 启动。最终版式和完整内容以导出文件为准，PDF 仍需兼容的本机 Chromium 浏览器。
4. 「任务日志」可筛选提醒或错误。监控页可添加当前清单、导入或导出列表、检查一次或持续监控。单轮检查和持续监控都可以在主窗口停止。程序会在抓页、处理图片或保存文件的下一个取消点停下。正在进行的请求可能需要先返回。

## 在工作区登录 X 岛

点工作区顶部的「登录 X 岛」或「设置 → 登录 X 岛」即可打开原生登录窗口，无需切换到经典版。登录后会保留清单和未保存的选项，清除旧预览。取消登录时，原有登录信息和预览都会保留。

- 勾选「记住登录状态」后，顶部显示「已配置登录」。保存在本机的饼干也可供经典版和命令行使用。站点仍可能要求重新登录，点此按钮即可重新打开登录窗口。
- 取消勾选「记住登录状态」时，顶部显示「本次登录」。此次登录只用于当前工作区的预览、导出和监控，关闭工作区后失效。此前保存的登录信息不会被覆盖。

代理、自检和更新仍在「设置 → 切换到经典版」。切换前请复制未提交的清单。重新打开程序时，界面取决于启动偏好和环境变量。

## 长串缺页时重试

「预览」只显示首页。导出时，程序会检查旧缓存和新下载的页面，发现整页回复重复就会尝试补抓。普通导出补抓后仍然缺页时，新写出的文件名会带「（未完整）」，保留已有的正常成品和图片目录。

先核对站点能否显示后续页。如需保留原件作对照，请先备份。再到「高级选项」检查「每串最多页数」，保留「续用缓存」、取消「跳过已有」后重新导出。补齐后会按正常名称写入。详见[长串恢复步骤](USAGE.md#长串只导出了一部分)。

## 边界与隐私

- 使用 WinForms 原生标题栏与缩放边框，DWM 装饰失败时保留系统样式。宿主只接受 EdgeChromium。
- HTML、CSS、JS、SVG 来自内置资源，无本地 HTTP 监听、CDN 或外部脚本。主文档的脚本和样式按内容计算 CSP 摘要。pywebview 的桥接包装函数使用 `new Function`，因此仅主文档允许 `unsafe-eval`。
- Python 服务只分发已命名的命令，配置接口只返回允许公开的字段。工作区发起登录时不传参数，登录窗口只向页面返回表示登录状态的布尔值。勾选「记住登录状态」会将登录饼干以明文保存在本机配置中。
- 帖子以纯文本送入独立文档的文本节点，再装入空权限 `sandbox` 的 `srcdoc`。子文档 CSP 禁止脚本、联网、表单和外部资源。正文不会作为 HTML 拼入可访问桌面接口的主文档。

## 验证和打包

常规 Linux 与 Windows 测试不安装 pywebview。Windows 经典界面测试仍须真实建窗。独立的 Windows 桌面任务会验证 .NET、WebView2 实机交互和打包后的启动。

```powershell
python tools/desktop_shot.py
python tools/desktop_probe.py --runs 3
python -m pip install pyinstaller==6.22.2
python tools/build_zip.py --desktop --out dist/desktop
Expand-Archive -Path 'dist/desktop/*.zip' -DestinationPath 'dist/desktop/check'
$exe = Get-ChildItem dist/desktop/check -Recurse -Filter xdao-export.exe
python tools/desktop_probe.py --exe $exe.FullName --runs 3
```

- 截图工具使用独立临时配置和离线数据，验证窗口边界、预览隔离、原生登录与取消、设置保存、快捷键导出、监控取消与切回经典版。输出到 `.test-artifacts/desktop-shot/`，公开截图更新流程见[维护规范](../MAINTENANCE.md)。
- 探针逐次启动独立进程，记录原生窗口可见、前端与 Python 完成往返并经过两次动画帧回调的耗时。不清空系统文件缓存。探针不会回退 Tk。
- `--desktop` 同时打入两套界面、前端资源、加载器、互操作组件和第三方许可证，不打包完整 WebView2 Runtime。省略该参数仅打包经典版。发布前核对 `THIRD_PARTY_LICENSES/README.txt` 和压缩包校验值。
