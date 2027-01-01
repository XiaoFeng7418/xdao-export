# 更新记录 · Changelog

[简体中文](README.md) · [English](README.en.md) · [下载已发布版本](https://github.com/XiaoFeng7418/xdao-export/releases)

## [v0.27.1](docs/releases/RELEASE_NOTES_v0.27.1.md) · 取消后继续导出与网络重试修复

- 首次导出中途取消后，校验并复用已保存的连续分页，减少重复下载。补齐最后一页保存后及楼层组装期间的取消检查，减少取消后继续处理的情况。
- 网络重试遵守设置中的请求间隔。超时、连接错误、429 和 5xx 重试均计入同一限速。修正命令行饼干参数的帮助文字。

## [v0.27.0](docs/releases/RELEASE_NOTES_v0.27.0.md) · 导出到指定楼层或回复号就停止

- 工作区、经典版和命令行都可指定截止楼层或回复号。主帖算第 1 楼，导出包含目标楼。程序读到目标页就停止请求后续页面。
- 限定范围的文件与全串文件分开保存。清空截止条件后可复用分页缓存继续导出全串。

## [v0.26.1](docs/releases/RELEASE_NOTES_v0.26.1.md) · 长串导出进度与工作区取消修复

- 经典版和工作区按页显示当前串的抓取、预取、缓存读取和补抓进度。写入单个文件或合并文件时会提示当前步骤。
- 工作区取消请求超时后可以重试。任务结束后即可开始下一项，迟到的取消请求不会影响新任务。

## [v0.26.0](docs/releases/RELEASE_NOTES_v0.26.0.md) · 长串缺页保护、经典版界面与工作区登录

- 检查新下载的页面和旧缓存，遇到整页回复重复时重新抓取。普通导出仍缺页时另存「（未完整）」副本，重名时加序号，保留原成品和图片目录。
- 在等待补抓时点「取消」可立即结束等待，程序不会再请求下一页。
- 合并时有整串抓取失败，剩余内容也会另存为「（未完整）」副本。导出报告单列未收录的串号。
- 监控发现末页异常缩短时保留旧文件。三个导出入口分别提示缺页和缺图。设置写入失败时保留原配置。
- 跳过已有成品时单独统计串数。Web 工作区选择 EPUB 时显示「逐串保存」。状态栏会提示 PDF 改存 HTML、跳过已有网页和批量导出部分失败。
- 经典版在后台估算缓存容量。清理时保留监控记录、成品和其他文件。图片被占用时保留引用它的分页，方便再次清理。检查目录写入权限时使用独立的临时文件，避免覆盖同名文件。
- 经典版可设为启动首选，调整浅色、深色布局和大字号显示，新增清单快捷键、日志筛选与错误定位。
- WebView2 工作区可直接打开原生登录窗口。修复刷新验证码时提交登录可能导致窗口卡住的问题。两种界面都支持临时登录，不覆盖之前保存的饼干。程序和日常浏览器各自登录。
- 浏览器登录窗口默认收起诊断详情。新生成的诊断文件只记录检查状态和部分计数。旧版诊断文件可能包含登录凭据，请勿分享。
- 修复命令行 `--watch` 未按合并清单、去重结果和串号上限执行的问题。
- 保留正文段落和列表层次，减少把代码示例里的图片标签当作附件的情况。

## [v0.25.11](docs/releases/RELEASE_NOTES_v0.25.11.md) · 修复批量导出同名串时的覆盖和误跳过

- 同一批逐串导出时，重名文件加串号区分；图片目录、PDF 转存和缺页报告使用对应名称。
- 续跑按最终文件名检查已有成品。需补导旧版遗漏的同名串时，建议重新导出到空目录。

## [v0.25.10](docs/releases/RELEASE_NOTES_v0.25.10.md) · 修复监控重复导出，补回丢失的成品并保留同名文件

- 按监控规则核对已导出的楼层、排版与主文件，避免重复写入或遗漏编辑；发生同名冲突时另存。
- 首次导出与补回文件不提醒，PDF 失败后继续重试。命令行首轮检查后按设定间隔等待。

## [v0.25.9](docs/releases/RELEASE_NOTES_v0.25.9.md) · 补齐增量导出漏掉的回复，监控缺页时保留原文件

- 修复同页新增、跨页增长和删帖缩页时的缓存复用，限页导出不再重读全部页文件。
- 末页校验同步保存编辑后的正文，避免重复报告主帖编辑。监控未抓全时保留旧文件，下次重试。

## [v0.25.8](docs/releases/RELEASE_NOTES_v0.25.8.md) · 让停止监控对当前串生效，修复经典版单轮检查

- 持续监控和单轮检查都能中途停止当前串，取消不记为失败。
- 经典版等待后台任务结束后才允许下一次写入，补回延迟到达的检查结果，避免重复通知。

## [v0.25.7](docs/releases/RELEASE_NOTES_v0.25.7.md) · 修正桌面预览范围，改进引用显示与退出清理

- 桌面预览读取截止范围内第一串，范围为空时不访问站点。修改上限后丢弃旧预览。
- 识别楼层开头的连续引用，提示首页预览的数量上限。关闭窗口时限时重试清理本次临时目录。

## [v0.25.6](docs/releases/RELEASE_NOTES_v0.25.6.md) · X 岛离线阅读支持点击引用跳转原楼

- HTML、EPUB、Markdown 和 PDF 打印源按实际收录的楼层生成本串引用。保留 X 岛正文外链和未收录的引用文字。
- 重复合并同一串时，目录和引用不再跳到第一份。原有文件可换目录重新导出。

## [v0.25.5](docs/releases/RELEASE_NOTES_v0.25.5.md) · 修正合并导出的缺图清单与失败重试

- CLI 和经典界面在写完合并文件后汇总缺图。三个入口均按串列缺页、按文件列缺图，不再多算一个串。
- 合并保存失败不再误报成功，重试保留原输入。经典界面取消抓取不再写出半份合并文件。
- PDF 失败回退到 HTML 时也遵守「已存在就跳过」，避免覆盖同名非空网页。跳过的文件不再沿用上一份成品的状态。
- 同一秒生成多份清单时自动编号；EPUB 清单说明未收录的图片，不再提示正文保留原链接。

## [v0.25.4](docs/releases/RELEASE_NOTES_v0.25.4.md) · 降低多图导出内存占用，保护已有成品

- HTML、EPUB 写盘和 PDF 源文档分批内嵌图片。上一份成品缺图，不再影响下一份下载和统计。
- HTML、Markdown、TXT、EPUB 和 PDF 写完才替换旧文件，避免写入中断时丢失旧成品。
- PDF 渲染失败且允许回退时，优先保留已经生成的 HTML，避免再次下载图片。

## [v0.25.3](docs/releases/RELEASE_NOTES_v0.25.3.md) · 修复批量导出和监控刷新时的图片目录

- 选择“存到同名目录”时，分别导出的 HTML 和 Markdown 不再误用上一份成品的图片路径。合并导出仍共用一个图片目录。
- 同名不同内容的图片分别保存。监控刷新时复用内容相同的编号副本，减少重复文件。图片分批下载、按正文顺序写入，降低大串导出时的内存占用。
- 经典版启动时复用有效的更新检查缓存，在下载前重新确认发布信息。

## [v0.25.2](docs/releases/RELEASE_NOTES_v0.25.2.md) · 保留公告外链，修正正文图片地址

- Markdown 和 EPUB 保留公告中的文字链接，TXT 在链接文字后附上网址。网址本身作标签时只显示一次。
- 修正部分正文图片被拼错地址或重复下载的问题。已内嵌的图片不再计入待下载或缺图数量。
- 减少长正文扫描时的临时内存，补充 Windows 发布包版本与第三方许可校验。

## [v0.25.1](docs/releases/RELEASE_NOTES_v0.25.1.md) · 修复 HTML 公告格式与外链

- 离线 HTML 保留公告的颜色、加粗和网页链接，深色模式下的红字、绿字和引用更易读。
- 经典版在关闭窗口或移除控件后停止更新检查的界面回调。

## [v0.25.0](docs/releases/RELEASE_NOTES_v0.25.0.md) · 双界面桌面版与导出前预览

- Windows 免安装包默认使用 WebView2，保留经典 Tk 界面和 CLI。支持隔离文字预览、专注阅读、任务日志筛选和串监控。
- 主窗口重排导出步骤，增加日志错误定位、可折叠筛选和 Windows 主题适配。
- 离线 HTML 支持跟随系统和手动切换主题，改进阅读导航、EPUB 排版和 PDF 打印样式。
- 拆分界面与浏览器模块，保留原有入口和配置，限制连续日志刷新与图片预取的开销。

## 历史版本

按版本号降序排列。点开版本可查看当时的发布说明与附件信息。

### v0.24.x

- [v0.24.2](docs/releases/RELEASE_NOTES_v0.24.2.md) · 修复首页排版与完善发行校验
- [v0.24.1](docs/releases/RELEASE_NOTES_v0.24.1.md) · 导出细节与随包许可打磨
- [v0.24.0](docs/releases/RELEASE_NOTES_v0.24.0.md) · B 岛公开串支持

### v0.23.x

- [v0.23.0](docs/releases/RELEASE_NOTES_v0.23.0.md) · 改进双栏界面与深浅配色

### v0.22.x

- [v0.22.5](docs/releases/RELEASE_NOTES_v0.22.5.md) · 把「用浏览器登录」的兜底分支都钉进用例
- [v0.22.4](docs/releases/RELEASE_NOTES_v0.22.4.md) · 打包自检改按 exe 的版本资源判
- [v0.22.3](docs/releases/RELEASE_NOTES_v0.22.3.md) · 让界面用例在小屏上也能过
- [v0.22.2](docs/releases/RELEASE_NOTES_v0.22.2.md) · 修上一版的自动检查配置
- [v0.22.1](docs/releases/RELEASE_NOTES_v0.22.1.md) · 把几个能踩到的坑修掉
- [v0.22.0](docs/releases/RELEASE_NOTES_v0.22.0.md) · 看得见还剩多久，也知道缺了什么

### v0.21.x

- [v0.21.21](docs/releases/RELEASE_NOTES_v0.21.21.md) · 抓页也能几页一起来了（可选项，默认不变）
- [v0.21.20](docs/releases/RELEASE_NOTES_v0.21.20.md) · Markdown 存目录时，图片也并发下载了
- [v0.21.19](docs/releases/RELEASE_NOTES_v0.21.19.md) · 静态检查清掉几处隐患
- [v0.21.18](docs/releases/RELEASE_NOTES_v0.21.18.md) · 界面代码的测试补了一轮
- [v0.21.17](docs/releases/RELEASE_NOTES_v0.21.17.md) · 合并导出的 PDF 有书签目录了
- [v0.21.16](docs/releases/RELEASE_NOTES_v0.21.16.md) · 导出大串时不再把整份成品先拼在内存里
- [v0.21.15](docs/releases/RELEASE_NOTES_v0.21.15.md) · 修「没标题的串导 EPUB 会失败」
- [v0.21.14](docs/releases/RELEASE_NOTES_v0.21.14.md) · 给登录框的握手与读饼干兜底补用例
- [v0.21.13](docs/releases/RELEASE_NOTES_v0.21.13.md) · 给导出线程内层与几处小函数补用例
- [v0.21.12](docs/releases/RELEASE_NOTES_v0.21.12.md) · 给界面上几处「不好走到」的分支补用例
- [v0.21.11](docs/releases/RELEASE_NOTES_v0.21.11.md) · 给界面里几个「后台动作」的成败两分支补用例
- [v0.21.10](docs/releases/RELEASE_NOTES_v0.21.10.md) · 给登录窗的失败分支与主窗口的几个动作补用例
- [v0.21.9](docs/releases/RELEASE_NOTES_v0.21.9.md) · 给一键升级的下载、自检、替换补用例
- [v0.21.8](docs/releases/RELEASE_NOTES_v0.21.8.md) · 给「挑选饼干」窗口与从串里读饼干补用例
- [v0.21.7](docs/releases/RELEASE_NOTES_v0.21.7.md) · 给主窗口的监控开关与登录/设置收尾补用例
- [v0.21.6](docs/releases/RELEASE_NOTES_v0.21.6.md) · 给登录窗后台线程补失败分支用例
- [v0.21.5](docs/releases/RELEASE_NOTES_v0.21.5.md) · 给监控成功路径与「保存日志」补用例
- [v0.21.4](docs/releases/RELEASE_NOTES_v0.21.4.md) · 给主窗口的几条动作补用例，失败时也得说话
- [v0.21.3](docs/releases/RELEASE_NOTES_v0.21.3.md) · 给登录对话框的两条轮询补用例，只防回退
- [v0.21.2](docs/releases/RELEASE_NOTES_v0.21.2.md) · 给界面队列轮询补用例（不吃用户行为，只防回退）
- [v0.21.1](docs/releases/RELEASE_NOTES_v0.21.1.md) · 修一个只在 Python 3.10 上出现的编译错误
- [v0.21.0](docs/releases/RELEASE_NOTES_v0.21.0.md) · 多个串可以合并导出成一个文件

### v0.20.x

- [v0.20.0](docs/releases/RELEASE_NOTES_v0.20.0.md) · Markdown 的图片也能存到同名目录，清单文件一次读进一批串

### v0.19.x

- [v0.19.7](docs/releases/RELEASE_NOTES_v0.19.7.md) · 把常用开发脚本收进仓库，同时量了导出内存峰值
- [v0.19.6](docs/releases/RELEASE_NOTES_v0.19.6.md) · 给请求层与一键升级里的守卫分支补用例
- [v0.19.5](docs/releases/RELEASE_NOTES_v0.19.5.md) · 发版时校验 Release 标题格式
- [v0.19.4](docs/releases/RELEASE_NOTES_v0.19.4.md) · 排障开关 --pdfdiag 在免安装包里真能用了
- [v0.19.3](docs/releases/RELEASE_NOTES_v0.19.3.md) · 备用推送工具改走本地 git 图，不再整条重建历史
- [v0.19.2](docs/releases/RELEASE_NOTES_v0.19.2.md) · 给自绘控件补交互与绘制用例
- [v0.19.1](docs/releases/RELEASE_NOTES_v0.19.1.md) · 给 CDP 传输层补齐协议层用例
- [v0.19.0](docs/releases/RELEASE_NOTES_v0.19.0.md) · 图片可以存到成品旁边的同名目录——HTML 本体不再背着几十 MB 的图片

### v0.18.x

- [v0.18.0](docs/releases/RELEASE_NOTES_v0.18.0.md) · 批量导出可以断点续跑了——成品已存在的串直接跳过

### v0.17.x

- [v0.17.7](docs/releases/RELEASE_NOTES_v0.17.7.md) · 程序起的浏览器窗改成一次性干净配置，不再自动登录 Edge、不再同步
- [v0.17.6](docs/releases/RELEASE_NOTES_v0.17.6.md) · 失败时也把对账日志写进运行日志；两处测试稳定化
- [v0.17.5](docs/releases/RELEASE_NOTES_v0.17.5.md) · 多扇窗再出现时，运行日志能对账
- [v0.17.4](docs/releases/RELEASE_NOTES_v0.17.4.md) · 点一次「用浏览器登录」不再冒出一串窗口
- [v0.17.3](docs/releases/RELEASE_NOTES_v0.17.3.md) · 一次点「用浏览器登录」冒出好几扇窗 —— 四个根因逐个修掉
- [v0.17.2](docs/releases/RELEASE_NOTES_v0.17.2.md) · 补测试，同时修掉推送工具的一处「假成功」
- [v0.17.1](docs/releases/RELEASE_NOTES_v0.17.1.md) · 导出与监控不再同时跑、PDF 超时预算补了用例
- [v0.17.0](docs/releases/RELEASE_NOTES_v0.17.0.md) · 导出可随时取消、监控条目能原地改

### v0.16.x

- [v0.16.0](docs/releases/RELEASE_NOTES_v0.16.0.md) · 图片处理补齐、EPUB 下图提速、监控可限页数

### v0.15.x

- [v0.15.0](docs/releases/RELEASE_NOTES_v0.15.0.md) · 界面与成品的字号都能调

### v0.14.x

- [v0.14.1](docs/releases/RELEASE_NOTES_v0.14.1.md) · 补齐开源协议、版权声明与免责声明
- [v0.14.0](docs/releases/RELEASE_NOTES_v0.14.0.md) · 导出范围（页数上限 + 串号截止），另修两处

### v0.13.x

- [v0.13.53](docs/releases/RELEASE_NOTES_v0.13.53.md) · 保存失败不再谎报成功
- [v0.13.52](docs/releases/RELEASE_NOTES_v0.13.52.md) · 修好「浏览器登录读到了 userhash 却说不认」的根因
- [v0.13.51](docs/releases/RELEASE_NOTES_v0.13.51.md) · 给「登录读不到 userhash」做现场取证（外加修两处会误导人的诊断）
- [v0.13.50](docs/releases/RELEASE_NOTES_v0.13.50.md) · 给发版脚本补一句 return（程序本身没变）
- [v0.13.49](docs/releases/RELEASE_NOTES_v0.13.49.md) · 一次「打扫屋子」的版本（功能与界面不变）
- [v0.13.48](docs/releases/RELEASE_NOTES_v0.13.48.md) · 把「实际是哪一扇、哪一只罐」写清楚
- [v0.13.47](docs/releases/RELEASE_NOTES_v0.13.47.md) · 去看看同一只浏览器里别的「罐」
- [v0.13.46](docs/releases/RELEASE_NOTES_v0.13.46.md) · 横条让位，对账行多两段
- [v0.13.45](docs/releases/RELEASE_NOTES_v0.13.45.md) · 不只看自己接的那一扇窗
- [v0.13.44](docs/releases/RELEASE_NOTES_v0.13.44.md) · 把「分区饼干」这件事的说法改准
- [v0.13.43](docs/releases/RELEASE_NOTES_v0.13.43.md) · 最后一批「谁报的」句子扫干净
- [v0.13.42](docs/releases/RELEASE_NOTES_v0.13.42.md) · 读饼干罐多问一条路 —— F12 里看得见的那条，程序也能读到了
- [v0.13.41](docs/releases/RELEASE_NOTES_v0.13.41.md) · 反复起不来的资料目录自己让位；收尾不再动还开着的窗
- [v0.13.40](docs/releases/RELEASE_NOTES_v0.13.40.md) · 浏览器「起来就退」时，把它自己写的最后几行话带出来
- [v0.13.39](docs/releases/RELEASE_NOTES_v0.13.39.md) · 配置目录里那族没人收的备用资料目录，现在会自己收干净
- [v0.13.38](docs/releases/RELEASE_NOTES_v0.13.38.md) · 不再动别人的端口文件；两扇窗时先看罐，有登录痕迹的那扇优先
- [v0.13.37](docs/releases/RELEASE_NOTES_v0.13.37.md) · 僵尸窗先收掉，对账再报「接=哪扇窗」—— 两扇窗两个罐，一眼分开
- [v0.13.36](docs/releases/RELEASE_NOTES_v0.13.36.md) · 钉稳你真正登录的那一页 —— 对账行再把浏览器「此刻有哪几页」列出来
- [v0.13.35](docs/releases/RELEASE_NOTES_v0.13.35.md) · 给每扇窗发一个号 —— 查清「你登的实际是不是程序在看的那扇窗」
- [v0.13.34](docs/releases/RELEASE_NOTES_v0.13.34.md) · 饼干明明在罐里，程序却读不到 —— 加第四读，并让程序自己报账
- [v0.13.33](docs/releases/RELEASE_NOTES_v0.13.33.md) · 程序实际在看哪个窗口 —— 现在窗口自己会说话
- [v0.13.32](docs/releases/RELEASE_NOTES_v0.13.32.md) · 你登的是你的浏览器，程序等的是它自己开的窗口 —— 现在它自己说破
- [v0.13.31](docs/releases/RELEASE_NOTES_v0.13.31.md) · 你关标签不算事，登录慢也不催了
- [v0.13.30](docs/releases/RELEASE_NOTES_v0.13.30.md) · 程序自己领饼干时，终于长得像你了
- [v0.13.29](docs/releases/RELEASE_NOTES_v0.13.29.md) · 浏览器里明明有的那块饼干，程序终于看得见了
- [v0.13.28](docs/releases/RELEASE_NOTES_v0.13.28.md) · 下载下来的包，能自己核对
- [v0.13.27](docs/releases/RELEASE_NOTES_v0.13.27.md) · 「写不进去」说得出原因，「打开目录」真的会去开
- [v0.13.26](docs/releases/RELEASE_NOTES_v0.13.26.md) · 等登录时不再空转，也不再什么都不说
- [v0.13.25](docs/releases/RELEASE_NOTES_v0.13.25.md) · 拿不到饼干时不再「什么都不说」，等登录也不再空转着连站点
- [v0.13.24](docs/releases/RELEASE_NOTES_v0.13.24.md) · 修掉领饼干路上会 404 的拼地址，并把登录状态与诊断摆到明处
- [v0.13.23](docs/releases/RELEASE_NOTES_v0.13.23.md) · 一个标签页都不动 —— 领饼干彻底交给 HTTP，卡在哪一步也写进日志
- [v0.13.22](docs/releases/RELEASE_NOTES_v0.13.22.md) · 自动应用饼干那一步搬回程序自己（0.13.21 的现场复验仍卡）
- [v0.13.21](docs/releases/RELEASE_NOTES_v0.13.21.md) · 自动切换饼干之后一直卡在那里（真机上报）
- [v0.13.20](docs/releases/RELEASE_NOTES_v0.13.20.md) · 登录慢一点就再也领不到饼干（0.13.18 真机复现）
- [v0.13.19](docs/releases/RELEASE_NOTES_v0.13.19.md) · 写明白「用浏览器登录」只支持 Chrome / Edge 这类内核
- [v0.13.18](docs/releases/RELEASE_NOTES_v0.13.18.md) · 免安装包里那份说明，补上五个命令行开关
- [v0.13.17](docs/releases/RELEASE_NOTES_v0.13.17.md) · 修「用浏览器登录」里第二种等不到登录成功
- [v0.13.16](docs/releases/RELEASE_NOTES_v0.13.16.md) · 公开内容里不再写「谁说的」
- [v0.13.15](docs/releases/RELEASE_NOTES_v0.13.15.md) · 修复登录成功后未检测到 userhash
- [v0.13.14](docs/releases/RELEASE_NOTES_v0.13.14.md) · 文档和注释里不再写「谁报的」
- [v0.13.13](docs/releases/RELEASE_NOTES_v0.13.13.md) · 说明浏览器登录使用独立资料目录
- [v0.13.12](docs/releases/RELEASE_NOTES_v0.13.12.md) · 窗口小的时候，说明文字不再被裁
- [v0.13.11](docs/releases/RELEASE_NOTES_v0.13.11.md) · 启动时把以前留下的临时资料目录扫掉
- [v0.13.10](docs/releases/RELEASE_NOTES_v0.13.10.md) · 临时资料目录，起不来的那次也会收掉
- [v0.13.9](docs/releases/RELEASE_NOTES_v0.13.9.md) · 「用浏览器登录」改用临时资料目录
- [v0.13.8](docs/releases/RELEASE_NOTES_v0.13.8.md) · 自检里把浏览器真启一次
- [v0.13.7](docs/releases/RELEASE_NOTES_v0.13.7.md) · 修「登录窗口里明明登进去了，程序却没登录上」
- [v0.13.6](docs/releases/RELEASE_NOTES_v0.13.6.md) · 环境自检里多了一个「试浏览器」，点一下就知道浏览器实际起不起得来
- [v0.13.5](docs/releases/RELEASE_NOTES_v0.13.5.md) · 多了一条 `--check-browser`，能当场查出「浏览器实际能不能起来」
- [v0.13.4](docs/releases/RELEASE_NOTES_v0.13.4.md) · 浏览器登录改用你指定的那个浏览器，并当场说清用的是谁
- [v0.13.3](docs/releases/RELEASE_NOTES_v0.13.3.md) · 认系统默认浏览器，并且「起来就退」不再一次定生死
- [v0.13.2](docs/releases/RELEASE_NOTES_v0.13.2.md) · 浏览器登录不再把「正常启动的时差」当成失败
- [v0.13.1](docs/releases/RELEASE_NOTES_v0.13.1.md) · 把「点一下就能升级」真正收尾
- [v0.13.0](docs/releases/RELEASE_NOTES_v0.13.0.md) · 点一下就能升级

### v0.12.x

- [v0.12.0](docs/releases/RELEASE_NOTES_v0.12.0.md) · 旧版本会自己告诉你有新版了

### v0.11.x

- [v0.11.0](docs/releases/RELEASE_NOTES_v0.11.0.md) · 出问题之前，先能自己查一遍

### v0.10.x

- [v0.10.2](docs/releases/RELEASE_NOTES_v0.10.2.md) · 改了两处措辞
- [v0.10.1](docs/releases/RELEASE_NOTES_v0.10.1.md) · 把打包版登录窗口那条路也核了一遍
- [v0.10.0](docs/releases/RELEASE_NOTES_v0.10.0.md) · 打包版也能导出 PDF 了

### v0.9.x

- [v0.9.0](docs/releases/RELEASE_NOTES_v0.9.0.md) · 监控列表可以备份和还原了

### v0.8.x

- [v0.8.0](docs/releases/RELEASE_NOTES_v0.8.0.md) · PDF 可以自己选纸张和页边距了

### v0.7.x

- [v0.7.0](docs/releases/RELEASE_NOTES_v0.7.0.md) · 登录不用再碰开发者工具

### v0.6.x

- [v0.6.1](docs/releases/RELEASE_NOTES_v0.6.1.md) · 邮箱登录失败时，终于会告诉你原因
- [v0.6.0](docs/releases/RELEASE_NOTES_v0.6.0.md) · 缺页会自己补抓，界面能换深色

### v0.5.x

- [v0.5.3](docs/releases/RELEASE_NOTES_v0.5.3.md) · 写不进去就自动换个地方，诊断脚本双击就能看
- [v0.5.2](docs/releases/RELEASE_NOTES_v0.5.2.md) · 写不进去的地方，现在就换地方
- [v0.5.1](docs/releases/RELEASE_NOTES_v0.5.1.md) · 不再因为「探针」写不进去就拒绝导出
- [v0.5.0](docs/releases/RELEASE_NOTES_v0.5.0.md) · 界面全面重做，看起来像 2020 年代的程序了

### v0.4.x

- [v0.4.0](docs/releases/RELEASE_NOTES_v0.4.0.md) · 监控到新回复时弹桌面通知

### v0.3.x

- [v0.3.3](docs/releases/RELEASE_NOTES_v0.3.3.md) · 任何错误都只给一句人话，不再弹 traceback
- [v0.3.2](docs/releases/RELEASE_NOTES_v0.3.2.md)
- [v0.3.1](docs/releases/RELEASE_NOTES_v0.3.1.md)
- [v0.3.0](docs/releases/RELEASE_NOTES_v0.3.0.md)

### v0.2.x

- [v0.2.2](docs/releases/RELEASE_NOTES_v0.2.2.md)
- [v0.2.1](docs/releases/RELEASE_NOTES_v0.2.1.md)
- [v0.2.0](docs/releases/RELEASE_NOTES_v0.2.0.md)
