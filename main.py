"""ZipVault 启动入口。

用法：
    python main.py            # 启动图形界面
"""
from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from app.ui.main_window import MainWindow, apply_dark_friendly, make_app_icon


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName('ZipVault')
    app.setOrganizationName('ZipVault')
    app.setWindowIcon(make_app_icon())
    apply_dark_friendly(app)
    win = MainWindow()
    win.show()
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
