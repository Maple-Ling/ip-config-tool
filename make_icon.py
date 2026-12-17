"""生成 IP 配置工具的程序图标。

设计语义：深蓝圆角底 + 白色双向箭头（⇄）+ 两端网络节点，
表达"一键切换网关"这一核心动作。小尺寸下靠大色块和粗线条保持辨识度。

纯 PySide6 QPainter 绘制，不依赖 Pillow / numpy。
输出：icon.png（256 预览）+ icon.ico（多尺寸，Vista+ 内嵌 PNG 格式）
"""
import io
import os
import struct

from PySide6.QtCore import QBuffer, QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QBrush,
)
from PySide6.QtGui import QGuiApplication


def draw_icon(size: int) -> QImage:
    """按给定边长绘制图标。所有几何量都按比例缩放，保证各尺寸一致。"""
    img = QImage(size, size, QImage.Format_ARGB32)
    img.fill(Qt.transparent)

    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.SmoothPixmapTransform, True)
    s = float(size)

    # ---- 背景：斜向深蓝渐变圆角方块 ----
    grad = QLinearGradient(s * 0.15, 0.0, s * 0.85, s)
    grad.setColorAt(0.0, QColor("#3A87D6"))
    grad.setColorAt(0.55, QColor("#1E5F9E"))
    grad.setColorAt(1.0, QColor("#0F3355"))

    bg = QPainterPath()
    radius = s * 0.235
    bg.addRoundedRect(QRectF(s * 0.02, s * 0.02, s * 0.96, s * 0.96), radius, radius)
    p.fillPath(bg, QBrush(grad))

    # ---- 顶部内高光，制造玻璃质感 ----
    gloss = QLinearGradient(0.0, 0.0, 0.0, s * 0.52)
    gloss.setColorAt(0.0, QColor(255, 255, 255, 46))
    gloss.setColorAt(1.0, QColor(255, 255, 255, 0))
    p.fillPath(bg, QBrush(gloss))

    # ---- 背景网格（仅较大尺寸，暗示网络；小尺寸会糊掉故省略）----
    if size >= 64:
        grid_pen = QPen(QColor(255, 255, 255, 26))
        grid_pen.setWidthF(max(1.0, s * 0.008))
        p.setPen(grid_pen)
        p.setClipPath(bg)
        step = s / 7.0
        for i in range(1, 7):
            p.drawLine(QPointF(i * step, 0), QPointF(i * step, s))
            p.drawLine(QPointF(0, i * step), QPointF(s, i * step))
        p.setClipping(False)

    # ---- 描边 ----
    p.setBrush(Qt.NoBrush)
    edge = QPen(QColor(255, 255, 255, 55))
    edge.setWidthF(max(1.0, s * 0.018))
    p.setPen(edge)
    p.drawPath(bg)

    # ---- 主体：双向箭头 ----
    arrow = QPen(QColor("#FFFFFF"))
    arrow.setWidthF(max(1.5, s * 0.098))
    arrow.setCapStyle(Qt.RoundCap)
    arrow.setJoinStyle(Qt.RoundJoin)
    p.setPen(arrow)

    y_top = s * 0.365
    y_bot = s * 0.635
    x_l = s * 0.215
    x_r = s * 0.785
    head_w = s * 0.135   # 箭头头部沿 X 的长度
    head_h = s * 0.118   # 箭头头部半高

    # 上箭头：向右
    p.drawLine(QPointF(x_l, y_top), QPointF(x_r - head_w * 0.55, y_top))
    p.drawLine(QPointF(x_r - head_w, y_top - head_h), QPointF(x_r, y_top))
    p.drawLine(QPointF(x_r - head_w, y_top + head_h), QPointF(x_r, y_top))

    # 下箭头：向左
    p.drawLine(QPointF(x_r, y_bot), QPointF(x_l + head_w * 0.55, y_bot))
    p.drawLine(QPointF(x_l + head_w, y_bot - head_h), QPointF(x_l, y_bot))
    p.drawLine(QPointF(x_l + head_w, y_bot + head_h), QPointF(x_l, y_bot))

    # ---- 两端网络节点圆点（较大尺寸才有意义）----
    if size >= 32:
        p.setPen(Qt.NoPen)
        dot_r = s * 0.062
        # 右上角青色高亮节点，作为视觉重点
        p.setBrush(QBrush(QColor("#5FE3C0")))
        p.drawEllipse(QPointF(x_r, y_top), dot_r, dot_r)
        p.setBrush(QBrush(QColor(255, 255, 255, 210)))
        p.drawEllipse(QPointF(x_l, y_bot), dot_r, dot_r)

    p.end()
    return img


def png_bytes(img: QImage) -> bytes:
    """把 QImage 编码成 PNG 字节流。

    注意：不要写成 QBuffer(QByteArray())。
    那个临时 QByteArray 会被立即回收，QBuffer 内部持有悬垂引用，
    save() 时会直接段错误（我实测踩过）。
    """
    buf = QBuffer()
    buf.open(QBuffer.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    data = bytes(buf.data())
    return data


def write_ico(path: str, sizes=(16, 24, 32, 48, 64, 128, 256)) -> None:
    """写出多尺寸 ICO。每个条目直接内嵌 PNG（Vista 及以上支持）。

    注意：dir_entries 与 blobs 必须分开累加，
    否则数据偏移会算错（我之前就踩了这个坑）。
    """
    entries = []
    for size in sizes:
        img = draw_icon(size)
        entries.append((size, png_bytes(img)))

    count = len(entries)
    header = struct.pack("<HHH", 0, 1, count)

    # 数据区起点 = 6 字节头 + 16 字节 * 条目数
    offset = 6 + 16 * count
    dir_entries = b""
    blobs = b""
    for size, data in entries:
        w = 0 if size >= 256 else size
        h = 0 if size >= 256 else size
        dir_entries += struct.pack(
            "<BBBBHHII",
            w, h, 0, 0, 1, 32, len(data), offset,
        )
        offset += len(data)
        blobs += data

    with open(path, "wb") as f:
        f.write(header + dir_entries + blobs)


def main() -> None:
    here = os.path.dirname(os.path.abspath(__file__))
    ico_path = os.path.join(here, "icon.ico")
    png_path = os.path.join(here, "icon_preview.png")

    # 256 预览图
    draw_icon(256).save(png_path, "PNG")
    # 多尺寸 ICO
    write_ico(ico_path)

    print("已生成:")
    print("  %s (%.1f KB)" % (png_path, os.path.getsize(png_path) / 1024))
    print("  %s (%.1f KB)" % (ico_path, os.path.getsize(ico_path) / 1024))

    with open(ico_path, "rb") as f:
        head = f.read(6)
    cnt = struct.unpack("<HHH", head)[2]
    print("  ICO 签名=%s 条目数=%d" % (head[:4].hex(), cnt))


if __name__ == "__main__":
    # 无显示环境（CI/远程终端）必须用 offscreen，
    # 否则 QApplication 初始化会段错误
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QGuiApplication([])
    main()
