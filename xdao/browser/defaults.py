"""浏览器资料目录、登录地址及启动等待时间的默认值。"""

USER_DATA_DIR_NAME = "browser-profile"
LOGIN_URL = "https://www.nmbxd1.com/Member/User/Index/login.html"
#: 端口文件更新后的宽限期（秒）。期间未响应的窗口按启动中处理，暂缓清理。
STARTING_GRACE = 120.0
#: 打开新窗口前，等待已有窗口调试端口就绪的最长时间（秒）。
STARTING_WAIT = 12.0
#: 检查调试端口的轮询间隔（秒）。
STARTING_POLL = 0.5
