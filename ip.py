"""IP 配置工具 —— 一键切换网关 / 静态 IP。

设计要点：
1. 网卡枚举、当前配置读取全部走 PowerShell 结构化 API，
   不再解析 netsh 的中文表格文本（列宽/语言/换行都不再影响结果）。
2. 配置存放在 exe 同级 config.json，绿色便携；首次启动自动生成示例。
3. 从托盘切换时用气泡提示反馈，不弹模态框抢焦点。
4. 所有写盘操作原子替换，避免写一半断电导致配置损坏。
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time

from PySide6.QtCore import (
    QCoreApplication,
    QEasingCurve,
    QPropertyAnimation,
    QSettings,
    Qt,
    QThread,
    QTimer,
    Signal,
)
from PySide6.QtGui import QAction, QActionGroup, QColor, QFont, QIcon, QPainter
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

APP_NAME = "IPConfigTool"
CONFIG_NAME = "config.json"

# 提示音配置文件名（放在 exe 同级，用户可直接替换）
SOUND_NAME = "notify.wav"

# 下拉框里代表「系统当前实际配置」的虚拟项
CURRENT_ITEM = "⌁ 当前系统（未保存）"

# 全自动模式（DHCP）在托盘/界面上的统一叫法
AUTO_DHCP_LABEL = "⚡ 自动获取（DHCP）"

# QSettings 存储键（与 config.json 分离，避免污染配置列表）
SETTINGS_ORG = "IPConfigTool"
SETTINGS_APP = "IPConfigTool"
SETTINGS_AUTO_DHCP = "auto_dhcp_on_start"

# 计划任务名（用于可靠的开机自启，支持提权程序）
TASK_NAME = "IPConfigTool"
# 旧的 Run 注册表路径（保留用于清理）
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

# 单实例通信通道名（Windows 下是命名管道）
IPC_SERVER_NAME = "IPConfigTool.single_instance"
# 第二个实例要求「唤醒已有窗口」时发送的暗号
IPC_ACTIVATE = b"ACTIVATE"

# PowerShell 输出解析用的分隔符（避免用空格分割导致名称含空格时出错）
PS_SEP = "|"


# region 路径与进程工具
def app_dir() -> str:
    """程序所在目录。

    打包后为 exe 所在目录，源码运行时为脚本目录。
    不用 os.getcwd()：开机自启时工作目录会变成 C:\\Windows\\System32。
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def resource_path(rel: str) -> str:
    """打包后内嵌资源的绝对路径。"""
    base = getattr(sys, "_MEIPASS", app_dir())
    return os.path.join(base, rel)


def run_cmd(args, timeout: int = 25):
    """执行命令，返回 (returncode, stdout_bytes)。

    要点：
    1. 显式 stdin=DEVNULL，避免 windowed 打包后继承到无效句柄；
    2. 返回原始 bytes，由调用方决定编码，避免 GBK/UTF-8 误判；
    3. 捕获所有异常，返回非零码而不是抛出。
    """
    try:
        result = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.returncode, (result.stdout or b"")
    except (subprocess.SubprocessError, OSError):
        return -1, b""


def decode(raw: bytes) -> str:
    """按 Windows 控制台实际编码解码。PowerShell 在中文系统默认输出 GBK。"""
    for enc in ("gbk", "utf-8", "mbcs"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def run_powershell(script: str) -> str:
    """执行 PowerShell 片段并返回文本输出。"""
    code, raw = run_cmd([
        "powershell", "-NoProfile", "-NonInteractive",
        "-ExecutionPolicy", "Bypass", "-Command", script,
    ])
    if code != 0:
        return ""
    return decode(raw)


def is_admin() -> bool:
    """当前进程是否有管理员权限。"""
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


# region 自绘提示窗
class ToastWindow(QWidget):
    """屏幕右下角的自绘提示窗。

    为什么不用系统 Toast：Windows 的 ToastEnabled 被关掉时
    （或应用以管理员权限运行）系统通知会静默不显示。
    自绘窗完全由 Qt 控制，不受系统通知设置影响。
    """

    def __init__(self, title: str, body: str, ok: bool = True):
        super().__init__(
            None,
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool,
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        # 不抢焦点，否则会打断游戏
        self.setAttribute(Qt.WA_ShowWithoutActivating)

        self._title = title
        self._body = body
        self._ok = ok
        self.resize(340, 92)

        self._reposition()
        self._fade = 1.0

    def _reposition(self):
        """放在主屏右下角，留出任务栏空间。"""
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        self.move(area.right() - self.width() - 16,
                  area.bottom() - self.height() - 16)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)

        # 圆角卡片
        p.setOpacity(self._fade)
        p.setBrush(QColor(30, 30, 32, 246))
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(self.rect().adjusted(1, 1, -1, -1), 10, 10)

        # 左侧状态色条
        accent = QColor("#5FE3C0") if self._ok else QColor("#FF6B6B")
        p.setBrush(accent)
        p.drawRoundedRect(1, 1, 5, self.height() - 2, 3, 3)

        # 标题
        f = QFont()
        f.setPixelSize(13)
        f.setBold(True)
        p.setFont(f)
        p.setPen(QColor("#FFFFFF"))
        p.drawText(18, 30, self._title)

        # 正文（超长自动截断，避免溢出）
        f2 = QFont()
        f2.setPixelSize(12)
        p.setFont(f2)
        p.setPen(QColor("#C9C9C9"))
        metrics = p.fontMetrics()
        text = metrics.elidedText(
            self._body, Qt.ElideRight, self.width() - 36
        )
        p.drawText(18, 56, text)

        # 第二行：状态标识
        p.setPen(accent)
        p.drawText(18, 78, "已生效" if self._ok else "切换失败")

    def popup(self, duration: int = 2600):
        """显示并自动关闭。"""
        self.show()
        self.raise_()
        QTimer.singleShot(duration, self._fade_out)

    def _fade_out(self):
        """淡出后关闭，避免硬切。"""
        self._anim = QPropertyAnimation(self, b"windowOpacity", self)
        self._anim.setDuration(260)
        self._anim.setStartValue(1.0)
        self._anim.setEndValue(0.0)
        self._anim.setEasingCurve(QEasingCurve.InQuad)
        self._anim.finished.connect(self.close)
        self._anim.start()


# endregion


# endregion


# region 单实例守卫
class SingleInstance:
    """保证只有一个程序实例在运行。

    背景：不限制的话双击多次会同时跑起多个实例，而每个实例都持有一份
    config.json 的内存副本。两个实例各自保存时会「最后写入者胜」，
    后保存的会把先保存的新增配置覆盖掉（实测会丢数据）。

    实现：用本地命名管道当锁。第一个实例 listen 成功；
    后来者 listen 失败，就发一个 ACTIVATE 暗号给已存在的实例，
    让已有窗口弹出来，然后自己退出。
    """

    def __init__(self, key: str = IPC_SERVER_NAME):
        self.key = key
        self.server = None
        self.on_activate = None
        self._acquired = False

    def acquire(self) -> bool:
        """尝试成为唯一实例。成功返回 True。"""
        # 先探测是否已有实例在监听
        probe = QLocalSocket()
        probe.connectToServer(self.key)
        if probe.waitForConnected(500):
            self._send_activate(probe)
            return False
        probe.abort()

        # 没有实例在监听，清理可能残留的管道后自己监听
        QLocalServer.removeServer(self.key)
        self.server = QLocalServer()
        # 不允许其他用户连入本管道
        self.server.setSocketOptions(QLocalServer.UserAccessOption)
        if not self.server.listen(self.key):
            self.server = None
            return False

        self.server.newConnection.connect(self._handle_connection)
        self._acquired = True
        return True

    @staticmethod
    def _send_activate(sock: QLocalSocket):
        """把激活暗号发出去并确保真正写入管道。

        Windows 命名管道上，单靠 flush()/waitForBytesWritten() 经常
        拿不到已写出字节（两者返回 False），直接 disconnect 会让
        管道在服务端 accept 前就关掉，暗号丢失。
        这里循环跑事件循环，直到字节数归零或超时。
        """
        sock.write(IPC_ACTIVATE)
        sock.flush()

        deadline = time.monotonic() + 1.5
        app = QCoreApplication.instance()
        while sock.bytesToWrite() > 0 and time.monotonic() < deadline:
            if app is not None:
                app.processEvents()
            time.sleep(0.01)

        sock.disconnectFromServer()
        while sock.state() != QLocalSocket.UnconnectedState \
                and time.monotonic() < deadline:
            if app is not None:
                app.processEvents()
            time.sleep(0.01)

    def _handle_connection(self):
        """收到后来者的连接：把已有窗口激活。"""
        while self.server.hasPendingConnections():
            conn = self.server.nextPendingConnection()
            if conn is None:
                continue
            # 数据可能晚一拍才到达，用定时器再补读一次，
            # 否则对方 write 后立刻 disconnect 时会漏掉暗号。
            QTimer.singleShot(0, lambda c=conn: self._read(c))
            QTimer.singleShot(120, lambda c=conn: self._read(c))
            conn.disconnected.connect(lambda c=conn: self._read(c))

    def _read(self, conn):
        """读取并处理后来者发来的暗号。"""
        try:
            if conn.bytesAvailable() <= 0:
                return
            data = bytes(conn.readAll())
        except RuntimeError:
            # 连接已被回收
            return
        if data.startswith(IPC_ACTIVATE) and self.on_activate:
            self.on_activate()

    def release(self):
        if self.server is not None:
            self.server.close()
            QLocalServer.removeServer(self.key)
            self.server = None
        self._acquired = False


# endregion


# region 配置数据结构
def normalize(config: dict) -> dict:
    """把配置规范成统一字段，容忍旧格式与缺失字段。"""
    return {
        "adapter": str(config.get("adapter", "")).strip(),
        "ip": str(config.get("ip", "")).strip(),
        "subnet": str(config.get("subnet", "")).strip(),
        "gateway": str(config.get("gateway", "")).strip(),
        "dns": str(config.get("dns", "")).strip(),
    }


def config_key(config: dict) -> tuple:
    """用于比对「当前状态」与「目标配置」的完整指纹。

    必须包含网关和子网：Lan / Kwrt 这类配置往往只有网关差 1，
    只比 IP+DNS 会把它们误判为一致而跳过切换。
    """
    c = normalize(config)
    return (c["ip"], c["subnet"], c["gateway"], c["dns"])


def is_dhcp(config: dict) -> bool:
    """配置是否代表「自动获取（DHCP）」模式。"""
    return normalize(config)["ip"].upper() == "DHCP"


def validate_ipv4(value: str) -> bool:
    """校验 IPv4 点分十进制格式。"""
    parts = value.split(".")
    if len(parts) != 4:
        return False
    for part in parts:
        if not part.isdigit():
            return False
        if not 0 <= int(part) <= 255:
            return False
        # 禁止 01 这种前导零写法
        if len(part) > 1 and part[0] == "0":
            return False
    return True


def match_config_name(current: dict, configs: dict):
    """把当前网卡状态匹配到配置名。

    返回 (name, is_exact)：
      - 命中某个配置 -> ("Lan", True)
      - 未命中任何配置 -> (None, False)，表示这是外部改的配置

    当前状态可能是用户手改、DHCP、或其他软件改的，
    因此匹配不到时返回 None，由调用方决定怎么展示。
    """
    if not current:
        return None, False

    target = config_key(current)
    for name, cfg in configs.items():
        # 网卡不同不算同一个配置
        if normalize(cfg)["adapter"] != current.get("adapter", ""):
            continue
        if is_dhcp(cfg) and is_dhcp(current):
            return name, True
        if config_key(cfg) == target:
            return name, True
    return None, False


def describe_state(current: dict) -> str:
    """把当前网卡状态格式化成人类可读的一行文本。"""
    if not current:
        return "未知"
    if is_dhcp(current):
        return "自动获取（DHCP）"
    parts = [current.get("ip") or "-"]
    if current.get("gateway"):
        parts.append("网关 " + current["gateway"])
    if current.get("dns"):
        parts.append("DNS " + current["dns"])
    return "  ".join(parts)


# endregion


# region 后台任务
class StateReader(QThread):
    """在后台线程读取网卡状态，避免阻塞 UI 线程。

    背景：netsh 单次调用约 40ms，切换时要连续调多次（写配置 + 回读校验），
    最坏情况超过 1 秒。如果跑在主线程，期间事件循环完全冻结，
    表现就是托盘右键点不开、界面卡死。
    """

    done = Signal(object)   # 参数为 config dict 或 None

    def __init__(self, adapter: str, parent=None):
        super().__init__(parent)
        self.adapter = adapter

    def run(self):
        try:
            result = _read_config(self.adapter)
        except Exception:
            result = None
        self.done.emit(result)


def _read_config(adapter: str):
    """与 IPConfigTool.get_current_config 等价的模块级函数，

    供后台线程调用（不依赖 QWidget 实例，避免跨线程访问 UI 对象）。
    """
    if not adapter:
        return None
    helper = _StateHelper()
    return helper.get_current_config(adapter)


class ApplyWorker(QThread):
    """后台执行切换：netsh 写入 + 回读校验 + 刷 DNS 缓存。

    这些操作合起来最坏会阻塞 1 秒以上，放主线程会让托盘右键点不开。
    """

    done = Signal(bool, str)   # (成功?, 错误信息)

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self.cfg = cfg

    def run(self):
        try:
            # 借用 IPConfigTool 的实现，但传一个无 UI 的替身，
            # 避免后台线程访问 QWidget
            helper = _StateHelper()
            ok, err = IPConfigTool._execute(helper, self.cfg)
        except Exception as e:
            ok, err = False, f"执行异常：{e}"
        self.done.emit(ok, err)


class _StateHelper:
    """把 IPConfigTool 的方法抽出来，供无 UI 环境/后台线程复用。"""

    def get_current_config(self, adapter: str):
        return IPConfigTool.get_current_config(self, adapter)

    def _read_via_netsh(self, adapter: str):
        return IPConfigTool._read_via_netsh(self, adapter)

    def _read_via_powershell(self, adapter: str):
        return IPConfigTool._read_via_powershell(self, adapter)

    def _verify(self, cfg: dict, retries: int = 2) -> str:
        return IPConfigTool._verify(self, cfg, retries)

    def _flush_dns(self):
        return IPConfigTool._flush_dns(self)

    def _describe(self, cfg: dict) -> str:
        return IPConfigTool._describe(self, cfg)


# endregion


class IPConfigTool(QMainWindow):
    def __init__(self):
        super().__init__()
        self.config_file = os.path.join(app_dir(), CONFIG_NAME)
        self.configs = {}
        self.config_actions = []

        self.setWindowTitle("IP 配置工具")
        self.setFixedSize(420, 440)

        self._init_components()
        self.load_config_file()
        self.init_tray()

        # 首次启动：没有任何配置时给一次引导提示
        if not self.configs:
            QTimer.singleShot(600, self._show_first_run_hint)

        # 启动时自动切 DHCP（用户勾选后才生效，默认关闭）
        if self._auto_dhcp_on_start():
            QTimer.singleShot(1500, self._auto_apply_dhcp_on_start)

    # region UI
    def _init_components(self):
        self.config_combo = QComboBox()
        self.adapter_combo = QComboBox()
        self.ip_input = QLineEdit()
        self.subnet_input = QLineEdit()
        self.gateway_input = QLineEdit()
        self.dns_input = QLineEdit()
        self._setup_ui()

    def _setup_ui(self):
        layout = QVBoxLayout()

        # 配置选择
        row = QHBoxLayout()
        row.addWidget(QLabel("配置:"))
        row.addWidget(self.config_combo, 1)
        layout.addLayout(row)

        # 配置增删
        btns = QHBoxLayout()
        self.new_btn = QPushButton("新建")
        self.del_btn = QPushButton("删除")
        btns.addWidget(self.new_btn)
        btns.addWidget(self.del_btn)
        layout.addLayout(btns)

        # 表单
        form = QFormLayout()
        self.adapter_combo.setEditable(True)  # 允许手填未连接的网卡
        # 填充网卡列表（不填的话 adapter_combo 为空，
        # 所有读状态的逻辑都拿不到数据）
        adapters = self.get_network_adapters() or ["以太网"]
        self.adapter_combo.addItems(adapters)
        form.addRow("网络适配器:", self.adapter_combo)
        form.addRow("IP 地址:", self.ip_input)
        form.addRow("子网掩码:", self.subnet_input)
        form.addRow("默认网关:", self.gateway_input)
        form.addRow("DNS 服务器:", self.dns_input)
        layout.addLayout(form)

        hint = QLabel("提示：IP 填 DHCP 表示自动获取地址")
        hint.setStyleSheet("color:#777;")
        layout.addWidget(hint)

        # 操作按钮
        acts = QHBoxLayout()
        self.save_btn = QPushButton("保存配置")
        self.apply_btn = QPushButton("应用配置")
        acts.addWidget(self.save_btn)
        acts.addWidget(self.apply_btn)
        layout.addLayout(acts)

        # 全自动模式：一键 DHCP，无需填写任何字段
        self.auto_btn = QPushButton(AUTO_DHCP_LABEL)
        self.auto_btn.setToolTip("自动获得 IP 地址 / 网关 / DNS，无需手动填写")
        layout.addWidget(self.auto_btn)

        container = QWidget()
        container.setLayout(layout)
        self.setCentralWidget(container)

        self.config_combo.currentIndexChanged.connect(self.load_selected_config)
        self.new_btn.clicked.connect(self.new_config)
        self.del_btn.clicked.connect(self.delete_config)
        self.save_btn.clicked.connect(self.save_config)
        self.apply_btn.clicked.connect(lambda: self.apply_config(notify_only=False))
        self.auto_btn.clicked.connect(lambda: self.apply_dhcp(notify_only=False))

    # endregion

    # region 网卡与当前状态（结构化 API）
    def get_network_adapters(self):
        """枚举已启用的物理网卡名称。

        用 Get-NetAdapter 拿结构化对象，避免解析 netsh 本地化表格。
        失败时退回 netsh，再失败给默认值。
        """
        out = run_powershell(
            "Get-NetAdapter -Physical | "
            "Where-Object {$_.Status -eq 'Up'} | "
            "ForEach-Object {$_.Name}"
        )
        names = [ln.strip() for ln in out.splitlines() if ln.strip()]
        if names:
            return names

        # 退路 1：不限物理网卡（虚拟机、虚拟网卡场景）
        out = run_powershell(
            "Get-NetAdapter | Where-Object {$_.Status -eq 'Up'} | "
            "ForEach-Object {$_.Name}"
        )
        names = [ln.strip() for ln in out.splitlines() if ln.strip()]
        if names:
            return names

        # 退路 2：netsh，中英文都认
        code, raw = run_cmd(["netsh", "interface", "show", "interface"])
        if code == 0:
            text = decode(raw)
            found = []
            for line in text.splitlines():
                if any(k in line for k in ("已连接", "Connected")):
                    parts = line.split()
                    if parts:
                        found.append(parts[-1])
            if found:
                return found

        return ["以太网"]

    def get_current_config(self, adapter: str):
        """读取指定网卡当前的 IP/掩码/网关/DNS。

        优先用 netsh（约 40ms），失败再退到 PowerShell（约 3200ms）。
        性能很关键：切换后要做回读校验，如果每次读都要 3 秒，
        界面会直接卡死。netsh 输出虽然要解析文本，
        但中英文标签都已兼容，且稳定可用。

        返回与 normalize() 同结构的 dict；读取失败返回 None。
        """
        if not adapter:
            return None

        result = self._read_via_netsh(adapter)
        if result is not None:
            return result
        return self._read_via_powershell(adapter)

    def _read_via_netsh(self, adapter: str):
        """用 netsh 读取网卡配置。约 40ms，是主路径。"""
        code, raw = run_cmd([
            "netsh", "interface", "ip", "show", "config",
            "name=" + adapter,
        ])
        if code != 0:
            return None
        text = decode(raw)
        if not text.strip():
            return None

        # DHCP 开启时没有静态 IP
        if re.search(r"(?:DHCP\s*(?:已启用|enabled))\s*[:：]\s*(?:是|Yes)",
                     text, re.IGNORECASE):
            return {"adapter": adapter, "ip": "DHCP",
                    "subnet": "", "gateway": "", "dns": ""}

        # IP：中文 "IP 地址"，英文 "IP Address"
        ip_m = re.search(r"(?:IP Address|IP 地址)\s*[:：]\s*([\d\.]+)", text)
        if not ip_m:
            return None

        # 掩码：中文 "(掩码 255.255.255.0)"，英文 "(mask 255.255.255.0)"
        mask_m = re.search(
            r"(?:\(\s*(?:mask|掩码)\s*([\d\.]+)\s*\))",
            text, re.IGNORECASE,
        )
        subnet = mask_m.group(1) if mask_m else ""

        # 网关：中文 "默认网关"，英文 "Default Gateway"
        gw_m = re.search(
            r"(?:Default Gateway|默认网关)\s*[:：]\s*([\d\.]+)",
            text, re.IGNORECASE,
        )
        gateway = gw_m.group(1) if gw_m else ""

        # DNS：中文 "静态配置的 DNS 服务器"，英文 "Statically Configured DNS Servers"
        dns_m = re.search(
            r"DNS\s*(?:Servers?|服务器)\s*[:：]\s*([\d\.,\s]+)",
            text, re.IGNORECASE,
        )
        dns = ""
        if dns_m:
            first = re.split(r"[,\s]+", dns_m.group(1).strip())
            dns = first[0] if first and first[0] else ""

        return {
            "adapter": adapter,
            "ip": ip_m.group(1).strip(),
            "subnet": subnet.strip(),
            "gateway": gateway.strip(),
            "dns": dns.strip(),
        }

    def _read_via_powershell(self, adapter: str):
        """用 PowerShell 读取网卡配置。约 3.2s，仅作 netsh 失败时的兜底。"""

        # 单引号转义，防止网卡名含单引号破坏 PowerShell 脚本
        safe = adapter.replace("'", "''")
        # 用占位符替换而不是 % 格式化，避免与 PowerShell 的 -f 语法冲突
        template = (
            "$ErrorActionPreference='SilentlyContinue';"
            "$ip = Get-NetIPAddress -InterfaceAlias '@ADAPTER@' -AddressFamily IPv4 | "
            "Where-Object {$_.PrefixOrigin -ne 'WellKnown'} | Select-Object -First 1;"
            "$gw = Get-NetIPConfiguration -InterfaceAlias '@ADAPTER@';"
            "$dns = (Get-DnsClientServerAddress -InterfaceAlias '@ADAPTER@' "
            "-AddressFamily IPv4).ServerAddresses -join ',';"
            "if ($ip) {"
            "  $ip.IPAddress + '@SEP@' + $ip.PrefixLength + '@SEP@' + "
            "    $gw.IPv4DefaultGateway.NextHop + '@SEP@' + $dns"
            "} else { 'DHCP' + '@SEP@' + '@SEP@' + '@SEP@' }"
        )
        script = template.replace("@ADAPTER@", safe).replace("@SEP@", PS_SEP)

        out = run_powershell(script).strip()
        if not out:
            return None
        # DHCP 分支：形如 DHCP|||
        if out.upper().startswith("DHCP"):
            return {"adapter": adapter, "ip": "DHCP",
                    "subnet": "", "gateway": "", "dns": ""}

        parts = out.split(PS_SEP)
        if len(parts) < 4:
            return None

        ip_addr = parts[0].strip()
        prefix = parts[1].strip()
        gateway = parts[2].strip()
        dns_raw = parts[3].strip()

        # PrefixLength 转点分掩码
        subnet = prefix_to_mask(prefix)
        # 只取首个 DNS，与配置结构保持一致
        dns = dns_raw.split(",")[0].strip() if dns_raw else ""

        return {
            "adapter": adapter,
            "ip": ip_addr,
            "subnet": subnet,
            "gateway": gateway,
            "dns": dns,
        }

    # endregion

    # region 配置读写
    def load_config_file(self):
        """加载配置文件；不存在时留空，等用户新建。"""
        self.configs = {}
        if not os.path.exists(self.config_file):
            return

        try:
            with open(self.config_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("配置根节点必须是对象")
            # 规范化每个条目，容忍旧格式
            for name, cfg in data.items():
                if isinstance(cfg, dict):
                    self.configs[name] = normalize(cfg)
        except Exception as e:
            # 损坏时先备份再继续，绝不静默丢数据
            backup = self.config_file + ".broken"
            try:
                os.replace(self.config_file, backup)
                detail = f"已备份为 {os.path.basename(backup)}"
            except OSError:
                detail = "备份失败"
            QMessageBox.critical(
                self, "配置文件损坏",
                f"读取 config.json 失败：{e}\n\n{detail}\n将以空配置启动。",
            )
            self.configs = {}

        self._rebuild_config_combo()

    def _rebuild_config_combo(self, prefer_system: bool = False):
        """重建下拉框，并根据系统真实状态自动选中对应项。

        规则：
          - 系统状态能匹配某个已保存配置 -> 选中它
          - 匹配不上（手改的 / 其他软件改的）-> 选中「当前系统」
            并把真实值填到表单，方便用户直接保存为新配置
        """
        self.config_combo.blockSignals(True)
        self.config_combo.clear()
        self.config_combo.addItem(CURRENT_ITEM)
        self.config_combo.addItems(self.configs.keys())

        # 按真实状态决定默认选中谁
        target = None
        if not prefer_system:
            adapter = self.adapter_combo.currentText()
            state = self.get_current_config(adapter) if adapter else None
            name, matched = match_config_name(state, self.configs)
            if matched and name:
                target = name

        if target is not None:
            self.config_combo.setCurrentText(target)
        else:
            self.config_combo.setCurrentIndex(0)

        self.config_combo.blockSignals(False)

        # 信号被屏蔽了，主动填一次表单
        self.load_selected_config()

    def _save_config_file(self) -> bool:
        """原子写入配置：先写临时文件再替换，避免写一半损坏。"""
        try:
            directory = os.path.dirname(self.config_file) or "."
            fd, tmp = tempfile.mkstemp(
                dir=directory, prefix=".config_", suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(self.configs, f, indent=4, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.config_file)
            except Exception:
                # 清理临时文件
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            return True
        except Exception as e:
            QMessageBox.critical(
                self, "保存失败",
                f"无法写入配置文件：\n{self.config_file}\n\n{e}\n\n"
                "若程序位于 Program Files 等受保护目录，请换到有写权限的位置。",
            )
            return False

    def load_selected_config(self):
        """把选中项填进输入框。

        如果选中的是「当前系统」虚拟项，则读真实网卡状态填入，
        方便用户直接在此基础上「新建」一个配置。
        """
        name = self.config_combo.currentText()
        if not name:
            return

        if name == CURRENT_ITEM:
            self._fill_from_system()
            return

        if name not in self.configs:
            return
        cfg = self.configs[name]
        self.adapter_combo.setCurrentText(cfg["adapter"])
        self.ip_input.setText(cfg["ip"])
        self.subnet_input.setText(cfg["subnet"])
        self.gateway_input.setText(cfg["gateway"])
        self.dns_input.setText(cfg["dns"])

    def _fill_from_system(self):
        """把系统当前真实网络配置填到表单。

        没匹配到已保存配置时，用户打开界面就能看到真实值，
        直接改个名字点「新建」即可保存。
        """
        adapter = self.adapter_combo.currentText()
        state = self.get_current_config(adapter) if adapter else None
        if state is None:
            self._clear_form()
            return

        if is_dhcp(state):
            self.ip_input.setText("DHCP")
            self.subnet_input.clear()
            self.gateway_input.clear()
            self.dns_input.clear()
            return

        self.ip_input.setText(state.get("ip", ""))
        self.subnet_input.setText(state.get("subnet", ""))
        self.gateway_input.setText(state.get("gateway", ""))
        self.dns_input.setText(state.get("dns", ""))

    def _clear_form(self):
        """清空表单输入框（保留网卡选择）。"""
        for field in (self.ip_input, self.subnet_input,
                      self.gateway_input, self.dns_input):
            field.clear()

    def _form_config(self) -> dict:
        """从输入框收集一份配置。"""
        return normalize({
            "adapter": self.adapter_combo.currentText(),
            "ip": self.ip_input.text(),
            "subnet": self.subnet_input.text(),
            "gateway": self.gateway_input.text(),
            "dns": self.dns_input.text(),
        })

    def save_config(self):
        """保存当前输入框内容到选中配置。"""
        name = self.config_combo.currentText()
        if not name or name == CURRENT_ITEM:
            # 「当前系统」不是一个可保存的条目，引导用户走新建
            reply = QMessageBox.question(
                self, "保存为配置",
                "「当前系统」是实时读取的，不能直接保存。\n\n是否把它保存为新配置？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes,
            )
            if reply == QMessageBox.Yes:
                self.new_config()
            return
        if not self._validate(self._form_config(), silent=False):
            return
        self.configs[name] = self._form_config()
        if self._save_config_file():
            self.update_config_menu()
            self._show_toast("已保存", f"配置【{name}】已保存")

    # endregion

    # region 校验
    def _validate(self, cfg: dict, silent: bool = True) -> bool:
        """校验配置合法性。silent=True 时不弹框，仅返回结果。"""
        def fail(msg):
            if not silent:
                QMessageBox.warning(self, "配置无效", msg)
            return False

        if not cfg["adapter"]:
            return fail("请选择网络适配器。")

        # DHCP 模式只校验网卡
        if is_dhcp(cfg):
            return True

        if not cfg["ip"]:
            return fail("请填写 IP 地址。")
        if not validate_ipv4(cfg["ip"]):
            return fail(f"IP 地址格式不正确：{cfg['ip']}")
        if not validate_ipv4(cfg["subnet"]):
            return fail(f"子网掩码格式不正确：{cfg['subnet']}")
        if cfg["gateway"] and not validate_ipv4(cfg["gateway"]):
            return fail(f"网关格式不正确：{cfg['gateway']}")
        if cfg["dns"] and not validate_ipv4(cfg["dns"]):
            return fail(f"DNS 格式不正确：{cfg['dns']}")
        return True

    # endregion

    # region 应用配置
    def apply_config(self, notify_only: bool = False, name: str = ""):
        """把当前表单内容应用到系统。

        执行部分（netsh 写入 + 回读校验 + 刷 DNS）全部放到后台线程，
        主线程立即返回，托盘菜单在切换过程中依然能响应。

        notify_only=True 时用托盘气泡反馈（从托盘菜单触发），
        否则用对话框（从主窗口触发）。
        """
        cfg = self._form_config() if not name else self.configs.get(name, {})
        return self._apply_cfg(cfg, notify_only)

    def apply_dhcp(self, notify_only: bool = False):
        """全自动模式：一键切到 DHCP，无需手填任何字段。

        只依赖当前选中的网卡，IP/掩码/网关/DNS 全交给路由器下发。
        这是「不用自己设置」的默认模式。
        """
        adapter = self.adapter_combo.currentText()
        if not adapter:
            self._report(
                "无法切换", "请先选择网络适配器。", notify_only, error=True,
            )
            return False
        cfg = normalize({"adapter": adapter, "ip": "DHCP"})
        return self._apply_cfg(cfg, notify_only)

    def _apply_cfg(self, cfg: dict, notify_only: bool = False):
        """执行切换的公共流程：校验 → 权限 → 后台线程。"""
        if not cfg:
            return False

        if not self._validate(cfg, silent=notify_only):
            return False

        if not is_admin():
            self._report(
                "权限不足", "修改网络配置需要管理员权限。",
                notify_only, error=True,
            )
            return False

        # 防止重复点击导致多个切换任务并发执行
        if getattr(self, "_worker", None) is not None and self._worker.isRunning():
            return False

        self._apply_ctx = (cfg, notify_only)
        self._worker = ApplyWorker(cfg, self)
        self._worker.done.connect(self._on_apply_done)
        self._worker.start()
        return True

    def _on_apply_done(self, ok, err):
        """后台切换完成，回到主线程反馈结果。"""
        cfg, notify_only = getattr(self, "_apply_ctx", (None, False))
        if cfg is None:
            return
        # 刷新托盘（异步读取，不阻塞）
        self.refresh_tray_state()
        if ok:
            self._report(
                "已切换",
                f"【{cfg['adapter']}】\n{self._describe(cfg)}",
                notify_only,
            )
        else:
            self._report("切换失败", err, notify_only, error=True)

    def _execute(self, cfg: dict):
        """执行 netsh 并回读校验。返回 (成功?, 错误信息)。

        注意：本方法内部会阻塞（netsh + sleep），
        必须在后台线程调用，不要直接在主线程用。

        流程：改地址 → 改 DNS → 回读比对 → 刷新 DNS 缓存。
        回读校验是必要的：netsh 返回码为 0 并不代表真的生效，
        多网卡、组策略接管、网卡忙时都会出现「假成功」。
        """
        adapter = cfg["adapter"]
        step_errors = []

        if is_dhcp(cfg):
            steps = [
                ["netsh", "interface", "ip", "set", "address",
                 f"name={adapter}", "dhcp"],
                ["netsh", "interface", "ip", "set", "dns",
                 f"name={adapter}", "dhcp"],
            ]
        else:
            addr = f"name={adapter}"
            steps = [
                ["netsh", "interface", "ip", "set", "address",
                 addr, "static", cfg["ip"], cfg["subnet"], cfg["gateway"]],
            ]
            if cfg["dns"]:
                steps.append(
                    ["netsh", "interface", "ip", "set", "dns",
                     addr, "static", cfg["dns"]]
                )

        for step in steps:
            code, raw = run_cmd(step)
            if code != 0:
                # 不立即退出：netsh 有时会返回非 0 但实际已生效，
                # 且中途退出会导致 DNS 没写，造成「网关改了 DNS 没改」的半成品状态。
                # 记下错误，继续执行剩余步骤，最后用回读校验定真伪。
                first_err = decode(raw).strip() or f"netsh 返回码 {code}"
                step_errors.append(first_err)

        # 回读校验：以系统真实状态为准，而不是 netsh 返回码
        mismatch = self._verify(cfg, retries=3)
        if mismatch:
            detail = mismatch
            if step_errors:
                detail += "\n\n命令输出：" + step_errors[0]
            return False, detail

        # 刷新 DNS 缓存，避免旧网关的解析结果残留
        self._flush_dns()
        return True, ""

    def _verify(self, cfg: dict, retries: int = 3) -> str:
        """回读网卡真实状态并与目标比对。

        一致返回空字符串；不一致返回描述差异的文本。

        比对规则：只校验用户真正填写的字段。
        如果配置里 DNS 留空，就不该拿空值去跟实际 DNS 比，
        否则永远不一致（实测会必然报失败）。

        网卡生效有延迟，不一致时逐步拉长间隔重试。
        """
        cfg = normalize(cfg)
        actual = None

        for attempt in range(retries + 1):
            if attempt:
                # 逐步拉长等待：0.25s / 0.5s / 0.8s
                time.sleep(0.25 * attempt)
            actual = self.get_current_config(cfg["adapter"])
            if actual is None:
                continue
            if IPConfigTool._matches(cfg, actual):
                return ""
        if actual is None:
            return "无法读取网卡状态，切换结果未知。"
        return (
            "切换后校验不一致。\n"
            f"期望：{self._describe(cfg)}\n"
            f"实际：{self._describe(actual)}"
        )

    @staticmethod
    def _matches(target: dict, actual: dict) -> bool:
        """判断实际状态是否满足目标配置。

        只比较目标里非空的字段，空字段视为「不限制」。
        IP 和掩码是必填项，其他项留空就不校验。
        """
        t = normalize(target)
        a = normalize(actual)

        if is_dhcp(t):
            return is_dhcp(a)

        # IP 必比
        if t["ip"] and t["ip"] != a["ip"]:
            return False
        # 掩码必比
        if t["subnet"] and t["subnet"] != a["subnet"]:
            return False
        # 网关留空则不校验
        if t["gateway"] and t["gateway"] != a["gateway"]:
            return False
        # DNS 留空则不校验
        if t["dns"] and t["dns"] != a["dns"]:
            return False
        return True

    def _flush_dns(self):
        """清空系统 DNS 缓存。失败不影响主流程。"""
        try:
            run_cmd(["ipconfig", "/flushdns"], timeout=10)
        except Exception:
            pass

    def _describe(self, cfg: dict) -> str:
        if is_dhcp(cfg):
            return "自动获取（DHCP）"
        return f"IP {cfg['ip']}  网关 {cfg['gateway'] or '-'}  DNS {cfg['dns'] or '-'}"

    def _report(self, title, body, notify_only, error=False):
        """统一反馈出口：一律用右下角提示窗。

        不管是托盘切换还是界面点「应用配置」，都用同一款自绘提示窗，
        不再弹 QMessageBox 打断操作。
        notify_only 参数保留是为了兼容旧调用点，已不影响行为。
        """
        self._show_toast(title, body, ok=not error,
                         duration=4200 if error else 2600)

    def _show_toast(self, title, body, ok=True, duration=2600):
        """显示右下角自绘提示窗。

        不依赖系统 Toast：ToastEnabled 关闭或程序以管理员权限运行时，
        系统通知会静默失效（本机实测 ToastEnabled=0）。
        """
        try:
            # 同时只保留一个提示窗，避免连续切换时堆积
            old = getattr(self, "_toast", None)
            if old is not None:
                try:
                    old.close()
                except RuntimeError:
                    pass

            toast = ToastWindow(f"{APP_NAME} · {title}", body, ok=ok)
            self._toast = toast
            toast.popup(duration)
        except Exception:
            # 提示窗失败不能影响切换本身
            pass

    # endregion

    # region 配置增删
    def new_config(self):
        """新建配置。"""
        name, ok = QInputDialog.getText(self, "新建配置", "配置名称：")
        name = (name or "").strip()
        if not ok or not name:
            return
        if name in self.configs:
            QMessageBox.warning(self, "重名", f"配置【{name}】已存在。")
            return

        cfg = self._form_config()
        if not self._validate(cfg, silent=False):
            return
        self.configs[name] = cfg
        if self._save_config_file():
            # 新建后直接选中新配置（不要走自动匹配，否则可能跳回「当前系统」）
            self.config_combo.blockSignals(True)
            self.config_combo.addItem(name)
            self.config_combo.setCurrentText(name)
            self.config_combo.blockSignals(False)
            self.load_selected_config()
            self.update_config_menu()

    def delete_config(self):
        """删除当前选中配置。"""
        name = self.config_combo.currentText()
        if name == CURRENT_ITEM:
            QMessageBox.information(
                self, "提示",
                "「当前系统」是实时读取的，不需要删除。",
            )
            return
        if not name or name not in self.configs:
            return
        reply = QMessageBox.question(
            self, "确认删除", f"确定删除配置【{name}】吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        del self.configs[name]
        if not self._save_config_file():
            # 写盘失败则回滚内存，避免界面与磁盘不一致
            self.configs[name] = {}
            return

        self.config_combo.blockSignals(True)
        idx = self.config_combo.currentIndex()
        self.config_combo.removeItem(idx)
        self.config_combo.blockSignals(False)

        # 删除后下拉框会自动选中相邻项，但信号被屏蔽了，
        # 不主动刷新的话输入框会停留在已删配置的数据上，
        # 此时点「应用配置」会把旧数据写到网卡（实测踩过）。
        if self.config_combo.count():
            self.load_selected_config()
        else:
            # 一个配置都不剩，清空表单避免残留误导
            self._clear_form()
        self.update_config_menu()

    # endregion

    # region 系统托盘
    def init_tray(self):
        self.tray_icon = QSystemTrayIcon(self)
        icon = self._load_icon()
        self.tray_icon.setIcon(icon)
        self.setWindowIcon(icon)

        self.tray_menu = QMenu()

        self.auto_start_action = QAction("开机自启", self, checkable=True)
        self.auto_start_action.setChecked(self._is_auto_start())
        self.auto_start_action.triggered.connect(self.toggle_auto_start)

        # 启动时自动切 DHCP：勾上后每次启动先尝试全自动获取
        self.auto_dhcp_action = QAction(
            "启动时自动切换 DHCP", self, checkable=True
        )
        self.auto_dhcp_action.setChecked(self._auto_dhcp_on_start())
        self.auto_dhcp_action.triggered.connect(self.toggle_auto_dhcp_on_start)

        # ★ 先放一个分隔线作锚点，配置项都插到它前面，
        #   这样「配置区」与「功能区」之间有明确分隔。
        self.config_separator = self.tray_menu.addSeparator()
        self.tray_menu.addAction(self.auto_start_action)
        self.tray_menu.addAction(self.auto_dhcp_action)
        self.tray_menu.addSeparator()

        self.open_btn_action = QAction("打开配置界面", self)
        self.open_btn_action.triggered.connect(self.show_window)
        self.tray_menu.addAction(self.open_btn_action)

        self.open_dir_action = QAction("打开配置目录", self)
        self.open_dir_action.triggered.connect(self.open_config_dir)
        self.tray_menu.addAction(self.open_dir_action)

        self.tray_menu.addSeparator()
        exit_action = QAction("退出", self)
        exit_action.triggered.connect(self.quit_app)
        self.tray_menu.addAction(exit_action)

        # 现在才填充配置项，它们会被插到「开机自启」之前
        self.update_config_menu()

        self.tray_icon.setContextMenu(self.tray_menu)
        self.tray_icon.activated.connect(self.on_tray_icon_activated)
        self.tray_icon.show()

        # 启动时立即同步一次真实状态，让托盘提示/勾选反映当前连的是哪个配置
        self.current_state = None
        self.current_config_name = None
        self.refresh_tray_state()

        # 定时轮询：外部（手动改 / 其他软件 / DHCP）改了配置也能及时反映
        self._state_timer = QTimer(self)
        self._state_timer.setInterval(5000)
        self._state_timer.timeout.connect(self._poll_state)
        self._state_timer.start()

    def _poll_state(self):
        """定时刷新托盘状态。

        读取本身在后台线程（refresh_tray_state 默认异步），
        这里不做任何同步阻塞调用。
        """
        if not self.adapter_combo.currentText():
            return
        self.refresh_tray_state()

    def _load_icon(self) -> QIcon:
        """按优先级查找图标；打包后优先用内嵌资源。"""
        for candidate in (
            resource_path("icon.ico"),
            os.path.join(app_dir(), "icon.ico"),
            os.path.join(app_dir(), "新建文件夹", "icon.ico"),
        ):
            if os.path.exists(candidate):
                icon = QIcon(candidate)
                if not icon.isNull():
                    return icon
        return self.windowIcon()

    def refresh_tray_state(self, notify: bool = False, async_read: bool = True):
        """刷新托盘图标提示、菜单勾选，反映当前真实网络状态。

        读取网卡状态默认放到后台线程（async_read=True），
        避免阻塞 UI 线程导致托盘右键点不开。
        """
        adapter = self.adapter_combo.currentText()
        if not adapter:
            self._apply_state(None, notify)
            return

        if not async_read:
            self._apply_state(self.get_current_config(adapter), notify)
            return

        # 上一个读取还没结束就不重复发起，避免堆积
        if getattr(self, "_reader", None) is not None and self._reader.isRunning():
            self._pending_notify = notify
            return

        self._pending_notify = notify
        self._reader = StateReader(adapter, self)
        self._reader.done.connect(self._on_state_read)
        self._reader.start()

    def _on_state_read(self, current):
        """后台读取完成，回到主线程更新 UI。"""
        notify = getattr(self, "_pending_notify", False)
        self._pending_notify = False
        self._apply_state(current, notify)

    def _apply_state(self, current, notify: bool = False):
        """把已读到的状态应用到托盘图标与菜单。"""
        self.current_state = current

        name, matched = match_config_name(current, self.configs)
        self.current_config_name = name if matched else None

        if current is None:
            tip = f"{APP_NAME}\n无法读取网卡状态"
        elif matched:
            tip = f"{APP_NAME} · {name}\n{describe_state(current)}"
        else:
            # 不在配置列表里，但依然把真实配置显示出来
            tip = f"{APP_NAME} · 其他配置\n{describe_state(current)}"

        self.tray_icon.setToolTip(tip)
        self.update_config_menu()

        if notify:
            self.tray_icon.showMessage(
                f"{APP_NAME} · 当前配置",
                tip.split("\n", 1)[-1],
                QSystemTrayIcon.Information, 2500,
            )

    def update_config_menu(self):
        """重建托盘菜单里的配置列表，并标记当前生效的那一项。"""
        for action in self.config_actions:
            self.tray_menu.removeAction(action)
        self.config_actions.clear()

        # 旧的互斥组跟着作废，避免残留 action 影响新勾选
        if getattr(self, "config_group", None) is not None:
            self.config_group.deleteLater()
            self.config_group = None

        current_name = getattr(self, "current_config_name", None)
        has_state = getattr(self, "current_state", None) is not None

        # 用互斥组保证任何时候只有一个配置被勾选。
        # 不用互斥组的话，QAction 点击时会自动 toggle 自己，
        # 但不会取消其他项，结果就是两个同时打勾。
        self.config_group = QActionGroup(self)
        self.config_group.setExclusive(True)

        # ★ 全自动模式（DHCP）始终放在配置列表最上面，
        #   当前已是 DHCP 且没有对应的已保存配置时勾选它。
        dhcp_now = bool(
            has_state and is_dhcp(self.current_state) and current_name is None
        )
        self.dhcp_action = QAction(AUTO_DHCP_LABEL, self)
        self.dhcp_action.setCheckable(True)
        self.dhcp_action.setChecked(dhcp_now)
        self.dhcp_action.triggered.connect(
            lambda _checked=False: self.apply_dhcp(notify_only=True)
        )
        self.config_group.addAction(self.dhcp_action)
        self.config_actions.append(self.dhcp_action)
        self.tray_menu.insertAction(self.config_separator, self.dhcp_action)

        if not self.configs:
            placeholder = QAction("（暂无配置）", self)
            placeholder.setEnabled(False)
            self.tray_menu.insertAction(self.config_separator, placeholder)
            self.config_actions.append(placeholder)
        else:
            for name in self.configs:
                action = QAction(name, self)
                action.setCheckable(True)
                action.setChecked(name == current_name)
                self.config_group.addAction(action)
                action.triggered.connect(
                    lambda _checked=False, n=name: self.apply_from_tray(n)
                )
                self.config_actions.append(action)
                self.tray_menu.insertAction(self.config_separator, action)

        # 当前配置不在列表里时，额外显示一行真实状态
        # （DHCP 项已表达当前状态时不重复）
        if has_state and current_name is None and not dhcp_now:
            info = QAction(
                "当前：" + describe_state(self.current_state), self
            )
            info.setEnabled(False)
            self.tray_menu.insertAction(self.config_separator, info)
            self.config_actions.append(info)

    def apply_from_tray(self, name: str):
        """托盘菜单点击配置：比对完整指纹后再决定是否切换。

        用缓存的 current_state 做比对（由后台定时器维护），
        避免在主线程同步调 netsh 导致右键菜单卡死。
        缓存不可用时直接执行切换，由回读校验保证最终正确性。
        """
        if name not in self.configs:
            return
        target = self.configs[name]

        current = getattr(self, "current_state", None)
        if current is None or current.get("adapter") != target["adapter"]:
            # 没有可用缓存，直接切换（切换后会自动回读校验）
            self._mark_pending(name)
            self.config_combo.setCurrentText(name)
            self.apply_config(notify_only=True, name=name)
            return

        same = (is_dhcp(current) and is_dhcp(target)) or \
               (config_key(current) == config_key(target))
        if same:
            # 已一致：提示窗告知，不重新写配置
            self._show_toast(
                "无需切换",
                f"当前已是【{name}】{describe_state(current)}",
                ok=True, duration=2200,
            )
            return

        # 点击后立即把勾选标在用户选中的项上，给明确反馈。
        # 切换完成后再由 refresh_tray_state 根据真实状态纠正。
        self._mark_pending(name)

        self.config_combo.setCurrentText(name)
        self.apply_config(notify_only=True, name=name)

    def _mark_pending(self, name: str):
        """把勾选标在指定配置上（切换中/切换后）。

        用户点哪个就应该看到哪个被勾上，
        否则得自己回忆刚刚点的是哪个。
        """
        for action in getattr(self, "config_actions", []):
            if action.isCheckable():
                action.setChecked(action.text() == name)
        self.current_config_name = name

    def on_tray_icon_activated(self, reason):
        if reason == QSystemTrayIcon.Trigger:
            self.show_window()

    def show_window(self):
        """打开配置界面。

        先同步系统真实状态：如果当前配置与任何已保存配置都对不上，
        就切到「当前系统」并把真实值填进表单，
        用户改个名字就能直接存成新配置。
        """
        try:
            self._sync_form_with_system()
        except Exception:
            pass
        self.refresh_tray_state()
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _sync_form_with_system(self):
        """把界面同步到系统真实状态。"""
        adapter = self.adapter_combo.currentText()
        state = self.get_current_config(adapter) if adapter else None
        if state is None:
            return

        name, matched = match_config_name(state, self.configs)

        self.config_combo.blockSignals(True)
        if matched and name:
            # 对得上某个配置：选中它
            self.config_combo.setCurrentText(name)
            self.config_combo.blockSignals(False)
            self.load_selected_config()
        else:
            # 对不上：选中「当前系统」并填真实值
            self.config_combo.setCurrentText(CURRENT_ITEM)
            self.config_combo.blockSignals(False)
            self._fill_from_system()

    def open_config_dir(self):
        try:
            os.startfile(app_dir())
        except Exception as e:
            QMessageBox.warning(self, "无法打开", str(e))

    def _show_first_run_hint(self):
        self.tray_icon.showMessage(
            f"{APP_NAME} 已启动",
            "还没有任何配置。左键点击托盘图标打开界面，填写 IP 后点「新建」。",
            QSystemTrayIcon.Information, 5000,
        )

    def _settings(self):
        """应用级设置（与 config.json 分开，避免污染配置列表）。"""
        return QSettings(SETTINGS_ORG, SETTINGS_APP)

    def _auto_dhcp_on_start(self) -> bool:
        """是否开启「启动时自动切换 DHCP」。"""
        return bool(self._settings().value(SETTINGS_AUTO_DHCP, False,
                                           type=bool))

    def toggle_auto_dhcp_on_start(self):
        """托盘菜单切换「启动时自动切换 DHCP」。"""
        enable = self.auto_dhcp_action.isChecked()
        self._settings().setValue(SETTINGS_AUTO_DHCP, enable)
        self._show_toast(
            "启动自动 DHCP",
            "已开启，下次启动自动获取" if enable else "已关闭",
        )

    def _auto_apply_dhcp_on_start(self):
        """启动时自动切 DHCP。已经是 DHCP 就跳过，不重复写网卡。"""
        if self.current_state is not None and is_dhcp(self.current_state):
            return
        self.apply_dhcp(notify_only=True)

    def _is_auto_start(self) -> bool:
        """是否已设置开机自启（计划任务存在即算）。"""
        if self._task_exists():
            return True
        settings = QSettings(RUN_KEY, QSettings.NativeFormat)
        return settings.value(APP_NAME) is not None

    def _task_exists(self) -> bool:
        """计划任务是否存在。"""
        code, _ = run_cmd(
            ["schtasks", "/Query", "/TN", TASK_NAME], timeout=15
        )
        return code == 0

    def _set_task(self, enable: bool) -> bool:
        """用计划任务设置/取消开机自启。

        为什么不用 Run 注册表键：
        ip.exe 的 manifest 是 requireAdministrator，
        Windows 的 Run 键启动项不会为程序弹 UAC，
        而是直接静默跳过 —— 表现就是「勾了但开机不启动」。
        计划任务可以声明 RunLevel=HighestAvailable，
        系统在登录时以提权身份直接拉起，不需要 UAC 弹窗。
        """
        if not getattr(sys, "frozen", False):
            # 源码模式不适合注册计划任务，退回 Run 键
            settings = QSettings(RUN_KEY, QSettings.NativeFormat)
            if enable:
                settings.setValue(
                    APP_NAME,
                    '"%s" "%s"' % (sys.executable,
                                    os.path.abspath(sys.argv[0])),
                )
            else:
                settings.remove(APP_NAME)
            return True

        exe_path = os.path.abspath(sys.executable)

        # 无论开关，先删旧任务，避免重复创建失败
        run_cmd(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], timeout=15)

        if not enable:
            # 顺手清掉可能存在的旧 Run 键
            QSettings(RUN_KEY, QSettings.NativeFormat).remove(APP_NAME)
            return True

        xml = self._task_xml(exe_path)

        import tempfile
        fd, tmp = tempfile.mkstemp(suffix=".xml")
        try:
            with os.fdopen(fd, "w", encoding="utf-16") as f:
                f.write(xml)
            code, raw = run_cmd(
                ["schtasks", "/Create", "/TN", TASK_NAME, "/XML", tmp, "/F"],
                timeout=25,
            )
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

        if code != 0:
            err = decode(raw).strip()[:300]
            QMessageBox.critical(
                self, "设置失败",
                "无法创建开机自启任务：\n%s\n\n"
                "可手动在「任务计划程序」中添加，"
                "或把快捷方式放进启动文件夹。" % err,
            )
            return False

        # 创建成功后清掉旧 Run 键，避免两处重复启动
        QSettings(RUN_KEY, QSettings.NativeFormat).remove(APP_NAME)
        return True

    @staticmethod
    def _task_xml(exe_path: str) -> str:
        """构造计划任务 XML：登录触发 + 最高权限运行。"""
        lines = [
            '<?xml version="1.0" encoding="UTF-16"?>',
            '<Task version="1.2" '
            'xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">',
            "  <Triggers>",
            "    <LogonTrigger>",
            "      <Enabled>true</Enabled>",
            "    </LogonTrigger>",
            "  </Triggers>",
            "  <Principals>",
            '    <Principal id="Author">',
            "      <LogonType>InteractiveToken</LogonType>",
            "      <RunLevel>HighestAvailable</RunLevel>",
            "    </Principal>",
            "  </Principals>",
            "  <Settings>",
            "    <MultipleInstancesPolicy>IgnoreNew"
            "</MultipleInstancesPolicy>",
            "    <DisallowStartIfOnBatteries>false"
            "</DisallowStartIfOnBatteries>",
            "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>",
            "    <AllowHardTerminate>true</AllowHardTerminate>",
            "    <StartWhenAvailable>true</StartWhenAvailable>",
            "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>",
            "    <Enabled>true</Enabled>",
            "  </Settings>",
            '  <Actions Context="Author">',
            "    <Exec>",
            "      <Command>%s</Command>" % exe_path,
            "      <Arguments>--autostart</Arguments>",
            "    </Exec>",
            "  </Actions>",
            "</Task>",
        ]
        return chr(10).join(lines) + chr(10)

    def toggle_auto_start(self):
        enable = self.auto_start_action.isChecked()
        ok = self._set_task(enable)
        if not ok:
            # 失败时回滚勾选状态
            self.auto_start_action.setChecked(not enable)
            return
        self._show_toast(
            "开机自启",
            "已开启，下次登录自动启动" if enable else "已关闭",
        )

    def quit_app(self):
        self.tray_icon.hide()
        QApplication.quit()

    # endregion


def prefix_to_mask(prefix: str) -> str:
    """把 PrefixLength（如 24）转成点分掩码（255.255.255.0）。"""
    try:
        n = int(str(prefix).strip())
    except (TypeError, ValueError):
        return ""
    if not 0 <= n <= 32:
        return ""
    bits = (0xFFFFFFFF << (32 - n)) & 0xFFFFFFFF if n else 0
    return ".".join(str((bits >> s) & 0xFF) for s in (24, 16, 8, 0))


def _boot_log(msg: str):
    """启动诊断日志，写到 exe 同级的 _boot.log。

    开机自启失败时靠它定位：记录进程启动、提权状态、
    单实例获取结果等关键节点。
    """
    try:
        import datetime
        path = os.path.join(app_dir(), "_boot.log")
        line = " | ".join([
            datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "pid=" + str(os.getpid()),
            "admin=" + str(is_admin()),
            msg,
        ])
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + chr(10))
    except Exception:
        pass


def main():
    _boot_log("main() 开始")

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    _boot_log("QApplication 已创建")

    # 单实例检查：必须在创建窗口之前，避免两个实例同时写 config.json
    guard = SingleInstance()
    if not guard.acquire():
        # 已有实例在跑，已经通知它弹窗口了，自己直接退出
        _boot_log("单实例检查失败：已有实例在运行，本次退出")
        return 0
    _boot_log("单实例获取成功")

    if not QSystemTrayIcon.isSystemTrayAvailable():
        _boot_log("系统托盘不可用，退出")
        QMessageBox.critical(None, "错误", "系统托盘不可用，程序无法启动。")
        guard.release()
        return 1
    _boot_log("托盘可用，准备创建主窗口")

    window = IPConfigTool()
    # 后来者双击时，把已有窗口唤到前台
    guard.on_activate = window.show_window
    window.hide()
    _boot_log("主窗口已隐藏，进入事件循环")

    try:
        return app.exec()
    finally:
        guard.release()


if __name__ == "__main__":
    sys.exit(main())
