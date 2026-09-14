"""生成 macOS .icns 应用图标：渲染多尺寸 PNG 后调用 iconutil 合成。

用法：.venv/bin/python scripts/make_icns.py [输出.icns]
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication  # noqa: E402

from app.ui.main_window import make_app_pixmap  # noqa: E402

# iconset 规范：普通尺寸 + @2x 尺寸
SPECS = [16, 32, 128, 256, 512]  # 每个生成 icon_NxN.png 与 icon_NxN@2x.png


def main() -> int:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else 'docs/zipvault.icns')
    out.parent.mkdir(parents=True, exist_ok=True)
    app = QApplication(sys.argv)
    with tempfile.TemporaryDirectory() as td:
        iconset = Path(td) / 'ZipVault.iconset'
        iconset.mkdir()
        for n in SPECS:
            for suffix, size in (('', n), ('@2x', n * 2)):
                pm = make_app_pixmap(size)
                target = iconset / ('icon_{}x{}{}.png'.format(n, n, suffix))
                if not pm.save(str(target)):
                    raise SystemExit('保存失败：{}'.format(target))
        subprocess.run(['iconutil', '-c', 'icns', str(iconset), '-o', str(out)],
                       check=True)
    print('icns OK ->', out)
    return 0


if __name__ == '__main__':
    sys.exit(main())
