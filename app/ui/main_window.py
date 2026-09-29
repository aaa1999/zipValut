"""ZipVault 主窗口：压缩 / 解压双模式图形界面。"""
from __future__ import annotations

import os
import threading
import time
import traceback
from pathlib import Path

from PySide6.QtCore import QRectF, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QCloseEvent, QColor, QDesktopServices, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QGroupBox, QHBoxLayout, QLabel,
    QLineEdit, QMainWindow, QMessageBox, QProgressBar, QPushButton, QSpinBox,
    QTabWidget, QVBoxLayout, QWidget,
)

from app.core.archiver import VOLUME_SIZE, compress_files, compress_folder
from app.core.cracker import (
    DIGITS, LOWERCASE, SPACE, SYMBOLS, UPPERCASE, crack_archive, normalize_charset,
    total_candidates,
)
from app.core.errors import ArchiveError, Cancelled
from app.core.extractor import extract_archive, inspect_archive
from app.core.fsutil import human_size

APP_NAME = 'ZipVault'


class Worker(QThread):
    """在后台线程执行引擎函数，通过信号汇报进度/结果。"""

    progress = Signal(str, int, int)   # 条目名, 已处理字节, 总字节
    succeeded = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn
        self.stop_event = threading.Event()
        self._last_emit = 0.0

    def _progress_cb(self, label: str, done: int, total: int) -> None:
        now = time.monotonic()
        if now - self._last_emit >= 0.05 or done >= total:
            self._last_emit = now
            self.progress.emit(label, done, total)

    def cancel(self) -> None:
        self.stop_event.set()

    def run(self) -> None:
        try:
            result = self._fn(progress=self._progress_cb, cancel=self.stop_event)
        except Cancelled:
            self.cancelled.emit()
            return
        except ArchiveError as e:
            self.failed.emit(str(e))
            return
        except Exception as e:  # 兜底：不让线程内异常无声消失
            traceback.print_exc()
            self.failed.emit('发生未预期的错误：{}'.format(e))
            return
        self.succeeded.emit(result)


def make_app_pixmap(size: int = 128) -> QPixmap:
    """程序化绘制应用图标（蓝色圆角方块 + 白色 Z），可按任意尺寸渲染。"""
    s = size / 128.0
    pm = QPixmap(size, size)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor('#2563eb'))
    p.setPen(QColor('#1d4ed8'))
    p.drawRoundedRect(QRectF(8 * s, 8 * s, 112 * s, 112 * s), 28 * s, 28 * s)
    font = QFont('Helvetica Neue')
    font.setBold(True)
    font.setPixelSize(max(1, int(88 * s)))
    p.setFont(font)
    p.setPen(QColor('#ffffff'))
    p.drawText(QRectF(0, 0, size, size), 0x84, 'Z')  # AlignCenter
    p.end()
    return pm


def make_app_icon(size: int = 128) -> QIcon:
    return QIcon(make_app_pixmap(size))


class PageBase(QWidget):
    """压缩/解压页共用骨架：路径选择行 + 选项 + 进度区 + 结果区。"""

    def __init__(self, window: 'MainWindow'):
        super().__init__()
        self.window = window
        self.worker: Worker | None = None
        self._speed_t0 = 0.0
        self._speed_done0 = 0

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(12)

        # -- 路径选择 -------------------------------------------------
        path_row = QHBoxLayout()
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText(self.path_placeholder())
        self.path_edit.textChanged.connect(self.on_path_changed)
        browse_btn = QPushButton('浏览…')
        browse_btn.setObjectName('secondaryBtn')
        browse_btn.clicked.connect(self.on_browse)
        path_row.addWidget(self.path_edit, 1)
        path_row.addWidget(browse_btn)
        root.addLayout(path_row)

        self.info_label = QLabel('')
        self.info_label.setObjectName('infoLabel')
        self.info_label.setWordWrap(True)
        root.addWidget(self.info_label)

        # -- 页面特定选项 ---------------------------------------------
        root.addWidget(self.build_options())

        # -- 进度区 ---------------------------------------------------
        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(False)
        self.progress_bar.hide()
        root.addWidget(self.progress_bar)

        self.status_label = QLabel('')
        self.status_label.setWordWrap(True)
        self.status_label.hide()
        root.addWidget(self.status_label)

        btn_row = QHBoxLayout()
        self.action_btn = QPushButton(self.action_title())
        self.action_btn.setObjectName('primaryBtn')
        self.action_btn.setEnabled(False)
        self.action_btn.clicked.connect(self.on_action)
        self.cancel_btn = QPushButton('取消')
        self.cancel_btn.setObjectName('dangerBtn')
        self.cancel_btn.clicked.connect(self.on_cancel)
        self.cancel_btn.hide()
        btn_row.addStretch(1)
        btn_row.addWidget(self.action_btn)
        btn_row.addWidget(self.cancel_btn)
        root.addLayout(btn_row)

        # -- 结果区 ---------------------------------------------------
        self.result_label = QLabel('')
        self.result_label.setWordWrap(True)
        self.result_label.hide()
        open_btn = QPushButton('打开所在文件夹')
        open_btn.setObjectName('secondaryBtn')
        open_btn.clicked.connect(self.on_open_folder)
        self.open_btn = open_btn
        open_btn.hide()
        root.addWidget(self.result_label)
        root.addWidget(open_btn)
        root.addStretch(1)

        self._reveal_dir: Path | None = None
        self._update_action_enabled()

    # -- 子类实现 -----------------------------------------------------
    def path_placeholder(self) -> str: ...
    def action_title(self) -> str: ...
    def build_options(self) -> QWidget: ...
    def validate(self) -> tuple: ...          # 返回 (ok, 错误消息)
    def start_job(self, progress, cancel) -> object: ...
    def on_browse(self): ...
    def on_path_changed(self): ...

    # -- 通用行为 -----------------------------------------------------
    def set_running(self, running: bool) -> None:
        self.action_btn.setVisible(not running)
        self.cancel_btn.setVisible(running)
        self.progress_bar.setVisible(running)
        self.status_label.setVisible(running)
        self.path_edit.setEnabled(not running)
        self.window.tabs.setEnabled(not running)

    def on_action(self) -> None:
        ok, err = self.validate()
        if not ok:
            QMessageBox.warning(self, APP_NAME, err)
            return
        self.result_label.hide()
        self.open_btn.hide()
        self._speed_t0 = time.monotonic()
        self._speed_done0 = 0
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.status_label.setText('正在准备…')
        self.worker = Worker(self.start_job)
        self.worker.progress.connect(self.on_progress)
        self.worker.succeeded.connect(self.on_success)
        self.worker.failed.connect(self.on_fail)
        self.worker.cancelled.connect(
            lambda: self.on_fail(self.cancel_message(), cancelled=True))
        self.set_running(True)
        self.worker.start()

    def on_cancel(self) -> None:
        if self.worker is not None:
            self.status_label.setText('正在取消…')
            self.worker.cancel()

    def on_progress(self, label: str, done: int, total: int) -> None:
        if total > 0:
            self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(min(done, total))
            pct = done * 100.0 / total
            now = time.monotonic()
            if now > self._speed_t0 + 0.5:
                speed = (done - self._speed_done0) / (now - self._speed_t0)
                self._speed_t0, self._speed_done0 = now, done
                speed_txt = '{}/s'.format(human_size(speed))
            else:
                speed_txt = ''
            extra = ' · {}'.format(speed_txt) if speed_txt else ''
            self.status_label.setText(
                '{}\n{} / {}（{:.1f}%{}）'.format(
                    label, human_size(done), human_size(total), pct, extra))

    def on_success(self, result) -> None:
        self.set_running(False)
        self.show_result(result)

    def on_fail(self, message: str, cancelled: bool = False) -> None:
        self.set_running(False)
        self.result_label.setText(message)
        self.result_label.setObjectName('errorLabel' if not cancelled else 'infoLabel')
        self.result_label.style().unpolish(self.result_label)
        self.result_label.style().polish(self.result_label)
        self.result_label.show()

    def show_result(self, result) -> None:
        raise NotImplementedError

    def cancel_message(self) -> str:
        return '已取消，临时文件已清理。'

    def on_open_folder(self) -> None:
        if self._reveal_dir is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._reveal_dir)))

    def _update_action_enabled(self) -> None:
        self.action_btn.setEnabled(self.validate()[0])


class CompressPage(PageBase):
    def __init__(self, window: 'MainWindow'):
        self._items: list = []       # 待压缩对象：[文件夹] / [文件] / [多个文件]
        self._setting_text = False
        self._last_scan = None       # (文件数, 总字节, items 快照)，切换分卷选项时免重扫
        self._scan_timer = None
        self._scan_gen = 0
        super().__init__(window)
        self._scan_timer = QTimer(self)
        self._scan_timer.setSingleShot(True)
        self._scan_timer.setInterval(400)
        self._scan_timer.timeout.connect(self._run_scan)

    def path_placeholder(self) -> str:
        return '选择要压缩的文件夹或文件（可直接输入路径）…'

    def action_title(self) -> str:
        return '开始压缩'

    def build_options(self) -> QWidget:
        container = QWidget()
        lay = QVBoxLayout(container)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        fmt_row = QHBoxLayout()
        fmt_row.addWidget(QLabel('压缩格式：'))
        self.fmt_combo = QComboBox()
        self.fmt_combo.addItem('zip（默认，兼容性最好）', 'zip')
        self.fmt_combo.addItem('7z（压缩率更高）', '7z')
        fmt_row.addWidget(self.fmt_combo, 1)
        lay.addLayout(fmt_row)

        split_box = QGroupBox('分卷')
        sb_lay = QVBoxLayout(split_box)
        self.nosplit_check = QCheckBox('不分卷（始终输出单个 zip，即使超过 40MB）')
        self.nosplit_check.toggled.connect(self._on_nosplit_toggled)
        sb_lay.addWidget(self.nosplit_check)

        enc_box = QGroupBox('加密（可选）')
        lay_e = QVBoxLayout(enc_box)
        self.enc_check = QCheckBox('使用密码保护（AES 对称加密）')
        self.enc_check.toggled.connect(self._on_enc_toggled)
        self.pw_edit = QLineEdit()
        self.pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.pw_edit.setPlaceholderText('密码')
        self.pw2_edit = QLineEdit()
        self.pw2_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.pw2_edit.setPlaceholderText('确认密码')
        self.show_pw_check = QCheckBox('显示密码')
        self.aes_combo = QComboBox()
        self.aes_combo.addItem('AES-256（推荐）', 256)
        self.aes_combo.addItem('AES-192', 192)
        self.aes_combo.addItem('AES-128（更快）', 128)
        self.aes_hint = QLabel('')
        self.aes_hint.setObjectName('infoLabel')
        algo_row = QHBoxLayout()
        algo_row.addWidget(QLabel('加密算法：'))
        algo_row.addWidget(self.aes_combo, 1)
        self.pw_hint = QLabel('')
        self.pw_hint.setObjectName('infoLabel')
        row1 = QHBoxLayout()
        row1.addWidget(self.pw_edit)
        row1.addWidget(self.pw2_edit)
        row1.addWidget(self.show_pw_check)
        lay_e.addWidget(self.enc_check)
        lay_e.addLayout(algo_row)
        lay_e.addWidget(self.aes_hint)
        lay_e.addLayout(row1)
        lay_e.addWidget(self.pw_hint)
        for w in (self.pw_edit, self.pw2_edit, self.show_pw_check, self.aes_combo):
            w.setEnabled(False)
        self.fmt_combo.currentIndexChanged.connect(self._update_algo_state)
        self._update_algo_state()
        self.pw_edit.textChanged.connect(lambda: self._pw_state())
        self.pw2_edit.textChanged.connect(lambda: self._pw_state())
        self.show_pw_check.toggled.connect(self._toggle_show_pw)

        lay.addWidget(split_box)
        lay.addWidget(enc_box)
        return container

    def _on_enc_toggled(self, on: bool) -> None:
        self._update_algo_state()
        for w in (self.pw_edit, self.pw2_edit, self.show_pw_check):
            w.setEnabled(on)
        if not on:
            self.pw_edit.clear()
            self.pw2_edit.clear()
        self._pw_state()

    def _update_algo_state(self) -> None:
        """加密算法可选性：zip 支持 AES-256/192/128；7z 规范固定 AES-256。"""
        is_zip = self.fmt_combo.currentData() == 'zip'
        self.aes_combo.setEnabled(self.enc_check.isChecked() and is_zip)
        if not self.enc_check.isChecked():
            self.aes_hint.setText('')
        elif is_zip:
            self.aes_hint.setText('')
        else:
            self.aes_hint.setText('7z 格式固定使用 AES-256（规范唯一选项）')

    def _toggle_show_pw(self, show: bool) -> None:
        mode = QLineEdit.EchoMode.Normal if show else QLineEdit.EchoMode.Password
        self.pw_edit.setEchoMode(mode)
        self.pw2_edit.setEchoMode(mode)

    def _pw_state(self) -> None:
        if self.enc_check.isChecked():
            p1, p2 = self.pw_edit.text(), self.pw2_edit.text()
            if not p1 and not p2:
                self.pw_hint.setText('')
            elif p1 == p2:
                self.pw_hint.setText('✓ 两次输入一致')
            else:
                self.pw_hint.setText('✗ 两次输入的密码不一致')
        else:
            self.pw_hint.setText('')
        self._update_action_enabled()

    # -- 扫描/信息栏 ---------------------------------------------------
    def _set_items(self, items) -> None:
        self._items = list(items)
        self._setting_text = True
        if len(items) == 1:
            self.path_edit.setText(str(items[0]))
        elif items:
            self.path_edit.setText('已选择 {} 个文件：{}'.format(
                len(items), '、'.join(p.name for p in items)))
        self._setting_text = False
        self._refresh_info()

    def _refresh_info(self) -> None:
        self._update_action_enabled()
        self._scan_gen += 1
        self._last_scan = None
        self.info_label.setText('')
        if self._scan_timer is not None:
            self._scan_timer.stop()
            if self._items:
                self.info_label.setText('正在统计大小…')
                self._scan_timer.start()

    def on_path_changed(self) -> None:
        if self._setting_text:
            return
        text = self.path_edit.text().strip()
        p = Path(text).expanduser() if text else None
        self._items = [p] if p is not None and (p.is_dir() or p.is_file()) else []
        self._refresh_info()

    def _on_nosplit_toggled(self, checked: bool) -> None:
        # 不重新扫描，直接按缓存的大小信息刷新文案
        if self._last_scan is not None:
            self._render_scan_info(self._last_scan)

    def _render_scan_info(self, scan: tuple) -> None:
        n, total, items = scan
        if self.nosplit_check.isChecked():
            suffix = '，将输出单个 zip（不分卷）'
        elif total > VOLUME_SIZE:
            suffix = '，超过 40MB，将分卷压缩（每卷 ≤ 40MB）'
        else:
            suffix = '，将输出单个 zip'
        size_txt = '{}{}'.format(human_size(total), suffix)
        if len(items) == 1 and items[0].is_dir():
            txt = '文件夹：共 {} 个文件 · {}'.format(n, size_txt)
        elif len(items) == 1:
            txt = '文件：{}（{}）'.format(items[0].name, size_txt)
        else:
            txt = '{} 个文件 · {}'.format(n, size_txt)
        self.info_label.setText(txt)

    def _run_scan(self) -> None:
        from app.core.fsutil import scan_folder
        items = list(self._items)
        gen = self._scan_gen

        def job(progress=None, cancel=None):
            if len(items) == 1 and items[0].is_dir():
                files, dirs, total = scan_folder(items[0])
                return len(files), total
            return len(items), sum(p.stat().st_size for p in items)

        def on_ok(stats):
            if gen != self._scan_gen:
                return
            n, total = stats
            self._last_scan = (n, total, items)
            self._render_scan_info(self._last_scan)

        def on_fail(err):
            if gen != self._scan_gen:
                return
            self.info_label.setText('无法读取：{}'.format(err))

        w = Worker(job, self)
        w.succeeded.connect(on_ok)
        w.failed.connect(on_fail)
        w.start()
        self._scan_worker = w  # 防止被 GC

    def on_browse(self) -> None:
        from PySide6.QtGui import QCursor
        from PySide6.QtWidgets import QMenu
        menu = QMenu(self)
        act_dir = menu.addAction('选择文件夹…')
        act_files = menu.addAction('选择文件（可多选）…')
        btn = self.sender()
        pos = (btn.mapToGlobal(btn.rect().bottomLeft())
               if btn is not None else QCursor.pos())
        chosen = menu.exec(pos)
        if chosen == act_dir:
            d = QFileDialog.getExistingDirectory(self, '选择要压缩的文件夹',
                                                 os.path.expanduser('~'))
            if d:
                self._set_items([Path(d)])
        elif chosen == act_files:
            fs, _ = QFileDialog.getOpenFileNames(
                self, '选择要压缩的文件（可多选）',
                os.path.expanduser('~'), '所有文件 (*)')
            if fs:
                self._set_items([Path(x) for x in fs])

    def validate(self):
        if not self._items:
            return False, '请先选择要压缩的文件夹或文件。'
        if self.enc_check.isChecked():
            p1, p2 = self.pw_edit.text(), self.pw2_edit.text()
            if not p1:
                return False, '请输入密码。'
            if p1 != p2:
                return False, '两次输入的密码不一致。'
        return True, ''

    def start_job(self, progress, cancel):
        pw = self.pw_edit.text() if self.enc_check.isChecked() else None
        split_mode = 'never' if self.nosplit_check.isChecked() else 'auto'
        fmt = self.fmt_combo.currentData() or 'zip'
        aes_bits = self.aes_combo.currentData() or 256
        if len(self._items) == 1 and self._items[0].is_dir():
            return compress_folder(self._items[0], password=pw,
                                   split_mode=split_mode, fmt=fmt,
                                   aes_bits=aes_bits,
                                   progress=progress, cancel=cancel)
        return compress_files(self._items, password=pw,
                              split_mode=split_mode, fmt=fmt,
                              aes_bits=aes_bits,
                              progress=progress, cancel=cancel)

    def show_result(self, res) -> None:
        self._reveal_dir = res.volumes[0].parent
        if len(res.volumes) == 1:
            body = '<b>压缩完成</b>：{}（{} → {}，用时 {:.1f}s）'.format(
                res.volumes[0].name, human_size(res.original_bytes),
                human_size(res.compressed_bytes), res.elapsed)
        else:
            names = '、'.join(v.name for v in res.volumes)
            body = ('<b>压缩完成</b>：共 {} 个分卷（{} → {}，用时 {:.1f}s）<br>{}'
                    .format(len(res.volumes), human_size(res.original_bytes),
                            human_size(res.compressed_bytes), res.elapsed, names))
        self.result_label.setText(body)
        self.result_label.setObjectName('okLabel')
        self.result_label.style().unpolish(self.result_label)
        self.result_label.style().polish(self.result_label)
        self.result_label.show()
        self.open_btn.show()


class ExtractPage(PageBase):
    def __init__(self, window: 'MainWindow'):
        self._inspect_gen = 0
        super().__init__(window)
        self._inspect_timer = QTimer(self)
        self._inspect_timer.setSingleShot(True)
        self._inspect_timer.setInterval(300)
        self._inspect_timer.timeout.connect(self._run_inspect)

    def path_placeholder(self) -> str:
        return '选择 zip / 7z 或分卷中的第一卷（如 data.zip.001）…'

    def action_title(self) -> str:
        return '开始解压'

    def build_options(self) -> QWidget:
        box = QGroupBox('密码')
        lay = QVBoxLayout(box)
        self.pw_edit = QLineEdit()
        self.pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.pw_edit.setPlaceholderText('压缩包未加密时留空')
        self.show_pw_check = QCheckBox('显示密码')
        self.show_pw_check.toggled.connect(
            lambda show: self.pw_edit.setEchoMode(
                QLineEdit.EchoMode.Normal if show else QLineEdit.EchoMode.Password))
        self.pw_edit.textChanged.connect(lambda: self._update_action_enabled())
        row = QHBoxLayout()
        row.addWidget(self.pw_edit, 1)
        row.addWidget(self.show_pw_check)
        lay.addLayout(row)
        return box

    def on_browse(self) -> None:
        f, _ = QFileDialog.getOpenFileName(
            self, '选择压缩包',
            os.path.expanduser('~'),
            '压缩包 (*.zip *.7z *.001 *.002 *.003 *.004 *.005 *.006 *.007 *.008 *.009);;所有文件 (*)')
        if f:
            self.path_edit.setText(f)

    def on_path_changed(self) -> None:
        self._update_action_enabled()
        self._inspect_gen += 1
        self.info_label.setText('')
        if self._inspect_timer is not None:
            self._inspect_timer.stop()
            if Path(self.path_edit.text()).is_file():
                self.info_label.setText('正在读取压缩包信息…')
                self._inspect_timer.start()

    def _run_inspect(self) -> None:
        gen = self._inspect_gen
        path = Path(self.path_edit.text()).expanduser()

        def job(progress=None, cancel=None):
            return inspect_archive(path)

        def on_ok(info):
            if gen != self._inspect_gen:
                return
            vol_txt = ('{} 个分卷'.format(len(info['volumes']))
                       if len(info['volumes']) > 1 else '单个文件')
            enc_txt = '🔒 已加密，需要密码' if info['encrypted'] else '未加密'
            self.info_label.setText(
                '{}（{}） · {} · {} 个文件 · 解压后约 {}'.format(
                    info.get('fmt', 'zip'), vol_txt, enc_txt, info['file_count'],
                    human_size(info['uncompressed'])))

        def on_fail(err):
            if gen != self._inspect_gen:
                return
            self.info_label.setText('⚠ {}'.format(err))

        w = Worker(job, self)
        w.succeeded.connect(on_ok)
        w.failed.connect(on_fail)
        w.start()
        self._inspect_worker = w

    def validate(self):
        p = Path(self.path_edit.text()).expanduser()
        if not p.is_file():
            return False, '请先选择一个有效的压缩包（zip / 7z 或其分卷）。'
        return True, ''

    def start_job(self, progress, cancel):
        path = Path(self.path_edit.text()).expanduser()
        pw = self.pw_edit.text() or None
        return extract_archive(path, password=pw, progress=progress, cancel=cancel)

    def show_result(self, tops) -> None:
        self._reveal_dir = tops[0].parent if tops else None
        names = '、'.join(t.name for t in tops)
        self.result_label.setText(
            '<b>解压完成</b>：{} 已释放到压缩包同级目录（重名内容已自动改名，未覆盖）'.format(names))
        self.result_label.setObjectName('okLabel')
        self.result_label.style().unpolish(self.result_label)
        self.result_label.style().polish(self.result_label)
        self.result_label.show()
        self.open_btn.show()


class CrackPage(PageBase):
    """找回密码页：对加密的 zip / 7z 按指定位数与字符集暴力枚举密码。

    仅适用于找回自己遗忘密码的压缩包。
    """
    MAX_LEN_LIMIT = 16

    def __init__(self, window: 'MainWindow'):
        self._inspect_gen = 0
        self._fmt = ''
        self._found_password = ''
        super().__init__(window)
        self.copy_btn = QPushButton('复制密码')
        self.copy_btn.setObjectName('secondaryBtn')
        self.copy_btn.clicked.connect(self._copy_password)
        self.copy_btn.hide()
        lay = self.layout()
        lay.insertWidget(lay.indexOf(self.open_btn), self.copy_btn)
        self._inspect_timer = QTimer(self)
        self._inspect_timer.setSingleShot(True)
        self._inspect_timer.setInterval(300)
        self._inspect_timer.timeout.connect(self._run_inspect)

    def path_placeholder(self) -> str:
        return '选择加密的 zip / 7z 压缩包（或分卷中的第一卷）…'

    def action_title(self) -> str:
        return '开始破解'

    def build_options(self) -> QWidget:
        box = QGroupBox('破解选项（仅用于找回自己遗忘的密码）')
        lay = QVBoxLayout(box)
        lay.setSpacing(10)

        cs_row = QHBoxLayout()
        self.digits_check = QCheckBox('数字 0-9')
        self.digits_check.setChecked(True)
        self.lower_check = QCheckBox('小写字母 a-z')
        self.upper_check = QCheckBox('大写字母 A-Z')
        self.symbols_check = QCheckBox('符号')
        self.space_check = QCheckBox('空格')
        cs_row.addWidget(self.digits_check)
        cs_row.addWidget(self.lower_check)
        cs_row.addWidget(self.upper_check)
        cs_row.addWidget(self.symbols_check)
        cs_row.addWidget(self.space_check)
        cs_row.addStretch(1)
        lay.addLayout(cs_row)

        custom_row = QHBoxLayout()
        custom_row.addWidget(QLabel('其他字符（可选）：'))
        self.custom_edit = QLineEdit()
        self.custom_edit.setPlaceholderText('额外加入候选的字符，如 abc你好123')
        custom_row.addWidget(self.custom_edit, 1)
        self.all_btn = QPushButton('全选字符')
        self.all_btn.setObjectName('secondaryBtn')
        self.all_btn.setToolTip('勾选全部分组：数字 + 小写 + 大写 + 符号 + 空格\n（共 95 个可打印 ASCII 字符，区分大小写）')
        self.all_btn.clicked.connect(self._select_all_charsets)
        custom_row.addWidget(self.all_btn)
        lay.addLayout(custom_row)

        len_row = QHBoxLayout()
        len_row.addWidget(QLabel('密码位数：'))
        self.min_spin = QSpinBox()
        self.min_spin.setRange(1, self.MAX_LEN_LIMIT)
        self.min_spin.setValue(4)
        len_row.addWidget(self.min_spin)
        len_row.addWidget(QLabel('至'))
        self.max_spin = QSpinBox()
        self.max_spin.setRange(1, self.MAX_LEN_LIMIT)
        self.max_spin.setValue(6)
        len_row.addWidget(self.max_spin)
        len_row.addWidget(QLabel('位'))
        len_row.addStretch(1)
        lay.addLayout(len_row)

        self.space_label = QLabel('')
        self.space_label.setObjectName('infoLabel')
        self.space_label.setWordWrap(True)
        lay.addWidget(self.space_label)

        for w in (self.digits_check, self.lower_check, self.upper_check,
                  self.symbols_check, self.space_check):
            w.toggled.connect(self._update_space_label)
        self.custom_edit.textChanged.connect(self._update_space_label)
        self.min_spin.valueChanged.connect(self._on_min_changed)
        self.max_spin.valueChanged.connect(self._on_max_changed)
        self._update_space_label()
        return box

    def _on_min_changed(self, val: int) -> None:
        if val > self.max_spin.value():
            self.max_spin.setValue(val)

    def _on_max_changed(self, val: int) -> None:
        if val < self.min_spin.value():
            self.min_spin.setValue(val)

    def _collect_charset(self) -> str:
        parts = []
        if self.digits_check.isChecked():
            parts.append(DIGITS)
        if self.lower_check.isChecked():
            parts.append(LOWERCASE)
        if self.upper_check.isChecked():
            parts.append(UPPERCASE)
        if self.symbols_check.isChecked():
            parts.append(SYMBOLS)
        if self.space_check.isChecked():
            parts.append(SPACE)
        parts.append(self.custom_edit.text())
        return normalize_charset(*parts)

    def _select_all_charsets(self) -> None:
        for w in (self.digits_check, self.lower_check, self.upper_check,
                  self.symbols_check, self.space_check):
            w.setChecked(True)

    def _group_names(self) -> list:
        names = []
        if self.digits_check.isChecked():
            names.append('数字')
        if self.lower_check.isChecked():
            names.append('小写')
        if self.upper_check.isChecked():
            names.append('大写')
        if self.symbols_check.isChecked():
            names.append('符号')
        if self.space_check.isChecked():
            names.append('空格')
        if self.custom_edit.text():
            names.append('自定义')
        return names

    def _update_space_label(self) -> None:
        charset = self._collect_charset()
        lo, hi = self.min_spin.value(), self.max_spin.value()
        if not charset:
            self.space_label.setText('请至少选择一种字符（或输入其他字符）。')
        else:
            groups = '+'.join(self._group_names()) or '仅自定义'
            total = total_candidates(len(charset), lo, hi)
            txt = ('当前设置：{}（{} 种字符，区分大小写）· {}-{} 位 · '
                   '组合总数约 {:,} 个').format(groups, len(charset), lo, hi, total)
            if total > 100_000_000:
                txt += '\n⚠ 搜索空间巨大，按暴力枚举可能耗时数小时以上，建议缩小范围。'
            self.space_label.setText(txt)
        if hasattr(self, 'action_btn'):  # build_options 阶段按钮尚未创建
            self._update_action_enabled()

    # -- 压缩包信息 ----------------------------------------------------
    def on_browse(self) -> None:
        f, _ = QFileDialog.getOpenFileName(
            self, '选择加密的压缩包',
            os.path.expanduser('~'),
            '压缩包 (*.zip *.7z *.001 *.002 *.003 *.004 *.005 *.006 *.007 *.008 *.009);;所有文件 (*)')
        if f:
            self.path_edit.setText(f)

    def on_path_changed(self) -> None:
        self._update_action_enabled()
        self._inspect_gen += 1
        self._fmt = ''
        self.info_label.setText('')
        if self._inspect_timer is not None:
            self._inspect_timer.stop()
            if Path(self.path_edit.text()).is_file():
                self.info_label.setText('正在读取压缩包信息…')
                self._inspect_timer.start()

    def _run_inspect(self) -> None:
        gen = self._inspect_gen
        path = Path(self.path_edit.text()).expanduser()

        def job(progress=None, cancel=None):
            return inspect_archive(path)

        def on_ok(info):
            if gen != self._inspect_gen:
                return
            self._fmt = info.get('fmt', '')
            if not info['encrypted']:
                self.info_label.setText('⚠ 该压缩包未加密，无需破解。')
                return
            vol_txt = ('{} 个分卷'.format(len(info['volumes']))
                       if len(info['volumes']) > 1 else '单个文件')
            self.info_label.setText('🔒 {}（{}）已加密'.format(self._fmt, vol_txt))
            self._update_space_label()

        def on_fail(err):
            if gen != self._inspect_gen:
                return
            self.info_label.setText('⚠ {}'.format(err))

        w = Worker(job, self)
        w.succeeded.connect(on_ok)
        w.failed.connect(on_fail)
        w.start()
        self._inspect_worker = w  # 防止被 GC

    # -- 任务 ------------------------------------------------------------
    def validate(self):
        p = Path(self.path_edit.text()).expanduser()
        if not p.is_file():
            return False, '请先选择一个有效的压缩包（zip / 7z 或其分卷）。'
        if not self._collect_charset():
            return False, '请至少选择一种字符，或输入其他字符。'
        if self.min_spin.value() > self.max_spin.value():
            return False, '密码最长位数不能小于最短位数。'
        return True, ''

    def start_job(self, progress, cancel):
        path = Path(self.path_edit.text()).expanduser()
        return crack_archive(path, charset=self._collect_charset(),
                             min_len=self.min_spin.value(),
                             max_len=self.max_spin.value(),
                             progress=progress, cancel=cancel)

    def cancel_message(self) -> str:
        return '已取消。'

    def on_action(self) -> None:
        self.copy_btn.hide()
        super().on_action()

    def on_fail(self, message: str, cancelled: bool = False) -> None:
        self.copy_btn.hide()
        super().on_fail(message, cancelled=cancelled)

    def _copy_password(self) -> None:
        if not self._found_password:
            return
        QApplication.clipboard().setText(self._found_password)
        self.copy_btn.setText('✓ 已复制')
        QTimer.singleShot(1500, lambda: self.copy_btn.setText('复制密码'))

    def on_progress(self, label: str, done: int, total: int) -> None:
        # 重写父类的字节口径：这里 done/total 是组合个数
        self.progress_bar.setRange(0, 1000)
        pct = done * 100.0 / total if total else 0.0
        self.progress_bar.setValue(min(1000, int(pct * 10)))
        now = time.monotonic()
        if now > self._speed_t0 + 0.5:
            speed = (done - self._speed_done0) / (now - self._speed_t0)
            self._speed_t0, self._speed_done0 = now, done
            speed_txt = '{:,.0f} 个/秒'.format(speed)
        else:
            speed_txt = ''
        extra = ' · {}'.format(speed_txt) if speed_txt else ''
        self.status_label.setText(
            '已尝试 {:,} / {:,} 个组合（{:.2f}%{}）\n当前：{}'.format(
                done, total, pct, extra, label))

    def show_result(self, res) -> None:
        self._reveal_dir = None
        self.open_btn.hide()
        self._found_password = res.password or ''
        if res.password is None:
            self.copy_btn.hide()
            self.result_label.setText(
                '未找到匹配的密码：已尝试 {:,} / {:,} 个组合，用时 {:.1f}s。<br>'
                '可扩大字符集或位数范围后重试。'.format(res.tried, res.total, res.elapsed))
            self.result_label.setObjectName('infoLabel')
        else:
            self.result_label.setText(
                '<b>破解成功</b>！密码是 <b>{}</b><br>'
                '（第 {:,} 个候选命中，共尝试 {:,} / {:,} 个组合，用时 {:.1f}s）'.format(
                    res.password, res.tried, res.tried, res.total, res.elapsed))
            self.result_label.setObjectName('okLabel')
            self.copy_btn.show()
        self.result_label.style().unpolish(self.result_label)
        self.result_label.style().polish(self.result_label)
        self.result_label.show()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('{} — 文件夹压缩 / 解压'.format(APP_NAME))
        self.setWindowIcon(make_app_icon())
        self.setMinimumSize(560, 640)

        central = QWidget()
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        header = QWidget()
        header.setObjectName('header')
        hlay = QVBoxLayout(header)
        hlay.setContentsMargins(24, 18, 24, 14)
        title = QLabel(APP_NAME)
        title.setObjectName('appTitle')
        subtitle = QLabel('zip · 7z 压缩解压 · AES 加密 · 自动分卷 · 忘记密码可暴力找回')
        subtitle.setObjectName('appSubtitle')
        hlay.addWidget(title)
        hlay.addWidget(subtitle)
        outer.addWidget(header)

        self.tabs = QTabWidget()
        self.compress_page = CompressPage(self)
        self.extract_page = ExtractPage(self)
        self.crack_page = CrackPage(self)
        self.tabs.addTab(self.compress_page, '压缩')
        self.tabs.addTab(self.extract_page, '解压')
        self.tabs.addTab(self.crack_page, '找回密码')
        outer.addWidget(self.tabs, 1)
        self.setCentralWidget(central)
        self.statusBar().showMessage('就绪')

    def closeEvent(self, event: QCloseEvent) -> None:
        pages = (self.compress_page, self.extract_page, self.crack_page)
        busy = any(p.worker is not None and p.worker.isRunning() for p in pages)
        if busy:
            ret = QMessageBox.question(
                self, APP_NAME,
                '有任务正在进行，退出将中止任务（已生成的临时内容会被清理）。确定退出吗？',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if ret != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            for p in pages:
                if p.worker is not None:
                    p.worker.cancel()
            # 给线程一点时间走清理逻辑
            deadline = time.time() + 3
            for p in pages:
                if p.worker is not None:
                    while p.worker.isRunning() and time.time() < deadline:
                        QThread.msleep(20)
        event.accept()


STYLE = """
QWidget { font-size: 14px; }
#header { background: #2563eb; }
#appTitle { color: white; font-size: 22px; font-weight: 700; }
#appSubtitle { color: #dbeafe; font-size: 13px; }
QLabel#infoLabel { color: #475569; }
QLabel#okLabel { color: #15803d; }
QLabel#errorLabel { color: #b91c1c; }
QLineEdit { padding: 7px 9px; border: 1px solid #cbd5e1; border-radius: 6px; background: white; }
QLineEdit:disabled { background: #f1f5f9; }
QPushButton { padding: 8px 18px; border-radius: 6px; }
QPushButton#primaryBtn { background: #2563eb; color: white; font-weight: 600; }
QPushButton#primaryBtn:hover { background: #1d4ed8; }
QPushButton#primaryBtn:disabled { background: #93c5fd; }
QPushButton#secondaryBtn { background: #e2e8f0; color: #1e293b; }
QPushButton#secondaryBtn:hover { background: #cbd5e1; }
QPushButton#dangerBtn { background: #fee2e2; color: #b91c1c; }
QPushButton#dangerBtn:hover { background: #fecaca; }
QProgressBar { border: 1px solid #cbd5e1; border-radius: 6px; background: #f1f5f9; min-height: 14px; max-height: 14px; }
QProgressBar::chunk { background: #2563eb; border-radius: 5px; }
QTabWidget::pane { border: 1px solid #e2e8f0; top: -1px; }
QTabBar::tab { padding: 9px 34px; font-weight: 600; color: #475569; }
QTabBar::tab:selected { color: #1d4ed8; border-bottom: 2px solid #2563eb; }
QTabBar::tab:hover { color: #1e293b; }
QGroupBox { font-weight: 600; border: 1px solid #e2e8f0; border-radius: 8px; margin-top: 12px; padding-top: 6px; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: #334155; }
"""


def apply_dark_friendly(app) -> None:
    app.setStyleSheet(STYLE)
