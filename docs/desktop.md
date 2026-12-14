# Windows 桌面端验证

在 Windows x64、Python 3.11 及以上的独立虚拟环境中执行以下命令。CLI 和经典 Tk 界面无需安装桌面依赖。

```powershell
python -m pip install -r requirements/desktop.txt pyinstaller==6.22.2
python -m pip check
python tools/desktop_probe.py --runs 3
python tools/build_zip.py --desktop --out dist/desktop
Expand-Archive -Path 'dist/desktop/*.zip' -DestinationPath 'dist/desktop/check'
$exe = Get-ChildItem dist/desktop/check -Recurse -Filter xdao-export.exe
python tools/desktop_probe.py --exe $exe.FullName --runs 3
```

`$env:XDAO_UI = 'webview'` 后执行 `python main.py` 打开技术预览。设为 `tk` 可打开经典版。
默认打包仍是经典版。`--desktop` 将两套界面一起打包，只带 WebView2 SDK 的加载器和互操作组件，运行时由 Windows 提供。

探针启动独立进程，记录标题栏可见、页面与 Python 往返成功并完成两次动画帧回调的耗时。记录中位数和首次结果，不清系统文件缓存。探针只关闭自己启动的实例。

## 界面边界

- 原生 WinForms 标题栏保留系统贴靠、缩放、阴影和关闭行为。DWM 装饰失败不影响使用。
- 仅允许 EdgeChromium。应用资源来自安装目录，无本地 HTTP 监听、CDN 或外部脚本。样式与脚本的 CSP 摘要在装载时计算。pywebview 6.2.1 以 `new Function` 生成桥接包装函数，主界面需要 `unsafe-eval`。
- 预览区由独立文档内的文本节点构建，放在空权限 `sandbox` 的 `srcdoc` 中。子文档的 CSP 禁止脚本、联网、表单和外部资源。正文不会作为 HTML 注入主界面。
- 常规测试矩阵不安装桌面依赖。Windows 使用单独的 Python 3.13 任务打包、解压、验证真实窗口，握手失败会中断任务。经典 Tk 测试仍须在 Windows 实际建窗。
