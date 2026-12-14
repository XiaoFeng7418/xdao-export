# v0.25.0 · 双界面桌面版与导出前预览

Windows 免安装包现在默认打开 WebView2 工作区。粘贴串地址后，点「预览」核对内容，选好格式和目录，按 `Ctrl+Enter` 即可导出。支持 X 岛与 B 岛公开串。

## 桌面与阅读

- 在左侧设置格式、图片和范围，在右侧查看预览、进度和任务日志。可以展开专注阅读、筛选错误，也可以在监控页管理清单。
- 预览只在点击时请求第一串的首页，使用当前登录状态。最多显示 30 楼，每楼最多 4000 字。正文在禁用脚本的隔离框架里以纯文本显示，不下载附件。完整内容与排版以导出结果为准。
- 界面可跟随系统或切换深浅色。离线 HTML 增加主题切换、目录与楼层导航，支持灯箱看图。EPUB 排版和 PDF 打印样式也有改进。

## 从旧版升级

- 继续使用已保存的配置、缓存和监控列表。原有命令行用法不变。登录、代理、自检与更新请从「设置」切换到经典版，切换前请复制尚未提交的清单。
- 新界面使用系统 Microsoft Edge WebView2 Runtime。缺少组件时自动打开经典版，也可在 PowerShell 中先设置 `$env:XDAO_UI = 'tk'`。PDF 导出仍需要兼容的本机 Chromium 浏览器。
- [桌面版指南](https://github.com/XiaoFeng7418/xdao-export/blob/v0.25.0/docs/desktop.md) · [使用指南](https://github.com/XiaoFeng7418/xdao-export/blob/v0.25.0/docs/USAGE.md) · [隐私说明](https://github.com/XiaoFeng7418/xdao-export/blob/v0.25.0/docs/PRIVACY.md)

## 附件

- `xdao-export-v0.25.0-win64.zip` 是 64 位 Windows 免安装包，无需安装 Python。核对后解压到可写目录，保留相邻的 `_internal` 文件夹，双击 `xdao-export.exe`。
- `xdao-export-v0.25.0-win64.zip.sha256` 是配套的 SHA256 校验文件。把两个文件放在同一目录，在 PowerShell 中执行以下命令。

```powershell
Get-FileHash .\xdao-export-v0.25.0-win64.zip -Algorithm SHA256
Get-Content .\xdao-export-v0.25.0-win64.zip.sha256
```

请确认两处摘要一致。当前发布包未进行代码签名，请从官方 Releases 页面下载。登录饼干以明文保存在本机，请勿分享配置或未经脱敏的日志。
