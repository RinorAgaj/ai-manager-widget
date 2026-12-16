"""Regenerate assets/icon.ico and assets/icon-256.png from ui/brand.py."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt6.QtGui import QGuiApplication  # noqa: E402

from ui import brand  # noqa: E402

app = QGuiApplication(sys.argv[:1])
(ROOT / 'assets' / 'icon.ico').write_bytes(brand.ico_bytes())
brand.render(256).save(str(ROOT / 'assets' / 'icon-256.png'))
print('wrote assets/icon.ico', (ROOT / 'assets' / 'icon.ico').stat().st_size, 'bytes')
