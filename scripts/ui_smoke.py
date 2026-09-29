"""UI 离屏冒烟测试：实例化主窗口，截图保存后自动退出（不需要显示器）。

用法：QT_QPA_PLATFORM=offscreen python scripts/ui_smoke.py [输出png]
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication  # noqa: E402

from app.ui.main_window import MainWindow, apply_dark_friendly  # noqa: E402


def main() -> int:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else 'docs/screenshot.png')
    out.parent.mkdir(parents=True, exist_ok=True)
    app = QApplication(sys.argv)
    apply_dark_friendly(app)
    win = MainWindow()
    win.resize(600, 680)
    win.show()

    results = []

    def grab_and_quit():
        win.grab().save(str(out))
        results.append(out.exists() and out.stat().st_size > 0)
        # 再切到解压页截一张
        win.tabs.setCurrentIndex(1)
        def grab2():
            out2 = out.with_name(out.stem + '-extract' + out.suffix)
            win.grab().save(str(out2))
            results.append(out2.exists())
            # 最后切到找回密码页截一张
            win.tabs.setCurrentIndex(2)
            def grab3():
                out3 = out.with_name(out.stem + '-crack' + out.suffix)
                win.grab().save(str(out3))
                results.append(out3.exists())
                app.quit()
            QTimer.singleShot(400, grab3)

        from PySide6.QtCore import QTimer
        QTimer.singleShot(400, grab2)

    from PySide6.QtCore import QTimer
    QTimer.singleShot(600, grab_and_quit)
    app.exec()
    assert all(results), '截图失败'
    print('UI smoke OK ->', out)
    return 0


if __name__ == '__main__':
    sys.exit(main())
