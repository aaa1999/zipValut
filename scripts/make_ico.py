"""生成 Windows .ico 应用图标（多尺寸合成，供 PyInstaller --icon 使用）。

用法：.venv/bin/python scripts/make_ico.py [输出.ico]
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PIL import Image  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app.ui.main_window import make_app_pixmap  # noqa: E402

SIZES = [16, 24, 32, 48, 64, 128, 256]


def main() -> int:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else 'docs/zipvault.ico')
    out.parent.mkdir(parents=True, exist_ok=True)
    app = QApplication(sys.argv)
    with tempfile.TemporaryDirectory() as td:
        pngs = []
        for s in SIZES:
            p = Path(td) / ('icon_{}.png'.format(s))
            if not make_app_pixmap(s).save(str(p)):
                raise SystemExit('渲染失败：{}'.format(p))
            pngs.append(Image.open(p))
        base = pngs[-1]  # 以 256 为基底保存，内嵌多尺寸
        base.save(str(out), format='ICO',
                  append_images=pngs[:-1],
                  sizes=[(s, s) for s in SIZES])
    print('ico OK ->', out)
    return 0


if __name__ == '__main__':
    sys.exit(main())
