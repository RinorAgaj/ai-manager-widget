"""AI Manager brand mark, rendered in code (no provider logos).

A dark rounded tile with a split control ring -- orange on the left (Claude),
blue on the right (Codex) -- and a centre dial needle: "one control centre
for both providers". The same renderer produces assets/icon.ico
(tools/make_icon.py) and the runtime fallback, so every surface matches.
"""
import struct

from PyQt6.QtCore import Qt, QRectF, QPointF, QBuffer, QByteArray, QIODevice
from PyQt6.QtGui import QImage, QPainter, QColor, QPen, QBrush, QLinearGradient, QIcon, QPixmap

ORANGE = '#ff9e3d'
BLUE = '#7aa2f7'
ICO_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def render(size: int) -> QImage:
    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    p = QPainter(image)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    s = float(size)
    tile = QRectF(s * 0.03, s * 0.03, s * 0.94, s * 0.94)
    grad = QLinearGradient(tile.topLeft(), tile.bottomRight())
    grad.setColorAt(0.0, QColor('#252538'))
    grad.setColorAt(1.0, QColor('#11111b'))
    p.setBrush(QBrush(grad))
    p.setPen(QPen(QColor('#3a3b55'), max(1.0, s * 0.02)))
    p.drawRoundedRect(tile, s * 0.22, s * 0.22)

    ring = QRectF(s * 0.22, s * 0.22, s * 0.56, s * 0.56)
    width = max(1.6, s * 0.105)
    gap = 16 if size >= 32 else 22          # degrees; wider gap stays visible at 16 px
    for color, start in ((ORANGE, 90 + gap / 2), (BLUE, -90 + gap / 2)):
        pen = QPen(QColor(color), width)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawArc(ring, int(start * 16), int((180 - gap) * 16))

    centre = QPointF(s * 0.5, s * 0.5)
    needle = QPen(QColor('#e6e9f5'), max(1.2, s * 0.07))
    needle.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(needle)
    p.drawLine(centre, QPointF(s * 0.62, s * 0.38))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor('#e6e9f5'))
    r = max(1.0, s * 0.075)
    p.drawEllipse(centre, r, r)
    p.end()
    return image


def _png(image: QImage) -> bytes:
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, 'PNG')
    return bytes(data)


def ico_bytes(sizes=ICO_SIZES) -> bytes:
    """Multi-resolution .ico with PNG-compressed entries (Windows Vista+)."""
    images = [(size, _png(render(size))) for size in sizes]
    header = struct.pack('<HHH', 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries, blobs = b'', b''
    for size, png in images:
        dim = 0 if size >= 256 else size
        entries += struct.pack('<BBBBHHII', dim, dim, 0, 0, 1, 32, len(png), offset)
        offset += len(png)
        blobs += png
    return header + entries + blobs


def app_icon() -> QIcon:
    """Prefer the packaged .ico; fall back to rendering the same mark."""
    try:
        from core.app_paths import resource_path
        ico = resource_path('assets', 'icon.ico')
        if ico.exists():
            icon = QIcon(str(ico))
            if not icon.isNull():
                return icon
    except Exception:
        pass
    icon = QIcon()
    for size in ICO_SIZES:
        icon.addPixmap(QPixmap.fromImage(render(size)))
    return icon
