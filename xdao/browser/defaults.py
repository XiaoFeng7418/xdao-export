"""供启动参数、窗口等待和资料目录共同使用的默认值。"""

USER_DATA_DIR_NAME = "browser-profile"
LOGIN_URL = "https://www.nmbxd1.com/Member/User/Index/login.html"
#: 「刚开出来、调试端口还没开始收连接」的宽限（秒）：端口文件是这次启动写的、
#: 或者浏览器进程是项目家的，就等等它，别再开一扇（v0.17.3）。
STARTING_GRACE = 120.0
#: 宽限重探最多等多久（秒）。等不到端口答话，才照常新开一扇。
STARTING_WAIT = 12.0
#: 宽限重探的轮询间隔（秒）。
STARTING_POLL = 0.5
