# Privacy policy · 隐私说明

_Last updated 2026-12-23 · 最近更新 2026-12-23_

## English

Xdao Thread Exporter runs locally. It has no analytics, advertising, telemetry or automatic crash reporting. It does not upload exports, settings or login details to the project maintainer.

### Data stored on the computer

- Selecting “记住登录状态” in either desktop interface saves the **login cookie** (`userhash`) **unencrypted** in the app’s configuration file. Leaving it unchecked keeps the login in the current workspace until you close it. Any previously saved login stays unchanged. The configuration file does not store your password.
- For **browser login**, the app uses a separate browser profile and does not read your everyday browser profile. The separate profile may retain site login data even if you leave “记住登录状态” unchecked.
- **Exports and caches:** exported documents, downloaded images and page caches are stored in the selected folders. Settings also record preferences and watch lists.
- **Local logs** may include URLs, local paths and account-related details. Check and redact logs before sharing them.
- **Browser login diagnostics** since v0.26.0 use a randomly named file in the temporary folder (`xdao-登录诊断-*.json`). It records the status of five checks and selected counts. It omits cookie values, URLs, paths and window numbers. Earlier versions may have saved credentials in diagnostic files. Upgrading leaves those files in place. Do not share them. The app never uploads logs or diagnostic files automatically.

### Network activity

- Export and monitoring request pages and images from the site and the image hosts listed on those pages. The app sets its `userhash` cookie for HTTPS connections to `nmbxd1.com` and `api.nmb.best` and their subdomains. GitHub update requests do not include site login cookies.
- Login and cookie activation also contact the site's account service. Account/password login submits credentials and CAPTCHA data to that service; login is not a read-only GET operation. Browser login opens the site's pages in a local Chromium browser.
- Selecting Preview requests the first page of the first thread with the configured site login, if any. It does not download attachments. The app displays text in a sandboxed frame. The desktop window uses a temporary WebView2 profile, separate from the browser used for login.
- The classic GUI in v0.25.2 contacts GitHub at startup to check for updates. The current source version reuses release information cached in the last 24 hours. Manual and command-line update checks contact GitHub directly. An upgrade started in the app downloads the release asset from GitHub's download infrastructure. These requests do not include site login cookies or exported thread content.
- Online self-checks test site connectivity. `python main.py --selftest --offline` omits those network checks; **`--offline` is a self-check option, not a global network firewall**.

The services receiving requests still receive ordinary connection information, such as the source IP address and HTTP headers. Any configured proxy and the external browser have their own data handling policies.

### Removing local data

Configuration, app-managed browser profiles, caches, logs and exports are ordinary local files. Close the app and its login browser before removing them. Deleting only the configuration file does not delete exports, caches or browser profiles. See the [user guide](USAGE.md) for configuration and cache locations.

For support, [open an issue](https://github.com/XiaoFeng7418/xdao-export/issues) with a minimal, redacted example. Never post passwords, cookies or private thread content.

## 中文

X岛串导出工具在本机运行，**没有统计、广告、遥测或自动崩溃上报**，不会向项目维护者上传成品、配置或登录信息。

### 本机保存的数据

- **登录饼干**　两种界面勾选「记住登录状态」时，程序会把 `userhash` 以**未加密明文**写入本机配置文件。取消勾选时，登录只在当前工作区生效，关闭后失效，不覆盖此前保存的饼干。配置文件不保存账号密码。
- **浏览器登录**　程序使用独立浏览器资料目录，不读取日常浏览器的资料目录。即使取消勾选「记住登录状态」，独立资料目录仍可能保留站点登录状态。
- **成品与缓存：**导出文件、下载图片与页面缓存保存在选定目录；配置还记录偏好与监控列表。
- **本地日志**　可能包含网址、本机路径和账号相关信息。分享前请检查并脱敏。
- **浏览器登录诊断**　从 v0.26.0 起，程序在临时目录生成随机命名的 `xdao-登录诊断-*.json`。文件只记录五项检查的状态和部分计数，不写入饼干值、网址、路径或窗口号。旧版诊断文件可能含有登录凭据，升级后仍会保留，请勿分享。程序不会自动上传日志或诊断文件。

### 联网范围

- 导出与监控会向站点请求页面，并从页面引用的图片地址获取图片。程序设置的 `userhash` 仅通过 HTTPS 发往 `nmbxd1.com`、`api.nmb.best` 及其子域名。GitHub 更新请求不携带站内登录饼干。
- 登录与应用饼干还会访问站点账号服务。账号密码登录会向该服务提交账号、密码和验证码，**并非所有请求都是只读 GET**；浏览器登录会在本机 Chromium 浏览器中打开站点页面。
- 点「预览」时，程序按站点使用已有的登录状态请求第一串首页，不下载附件。文字显示在沙箱框架中。桌面窗口使用临时 WebView2 资料目录，与登录浏览器分开。
- v0.25.2 的经典版每次启动都会向 GitHub 查询发布信息。当前源码版启动时会复用 24 小时内的缓存。手动检查更新和命令行查版本时会实时查询 GitHub。主动启动升级后，还会从 GitHub 的下载服务获取发布包。这些请求不包含站内登录饼干或导出内容。
- 联网自检会测试站点连接。`python main.py --selftest --offline` 省略这些联网检查；**`--offline` 仅用于离线自检，不是全局禁止联网开关**。

接收请求的服务仍会获得源 IP、HTTP 请求头等正常连接信息；配置的代理与外部浏览器也有各自的数据处理规则。

### 删除本机数据

配置、程序管理的浏览器资料目录、缓存、日志与成品都是普通文件，关闭程序及登录浏览器后可分别删除。仅删除配置文件不会连带删除成品、缓存或浏览器资料目录。位置说明见[使用指南](USAGE.md)。

需要支持时，可提交[问题反馈](https://github.com/XiaoFeng7418/xdao-export/issues)，提供最小化、已脱敏的示例；不要附带密码、饼干或私密串内容。
