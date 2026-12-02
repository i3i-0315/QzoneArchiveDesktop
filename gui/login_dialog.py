"""Account selection and QR sign-in for the desktop archive."""
from pathlib import Path

from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import QDesktopServices, QPixmap
from PyQt6.QtWidgets import (QDialog, QFileDialog, QFrame, QHBoxLayout, QMessageBox, QScrollArea, QStackedWidget,
                             QVBoxLayout, QWidget)

from gui.archive_ui import archive_print, brand_mark, button, label
from gui.workers import QrLoginWorker

QR_SIZE = 184


class LoginDialog(QDialog):
    def __init__(self, service, parent=None):
        super().__init__(parent)
        self.service = service
        self.result_cookies = None
        self._workers = set()
        self._qr_worker = None
        self.setWindowTitle('登录 QQ 空间')
        self.setModal(True)
        self.setMinimumSize(620, 385)
        self.resize(736, 432)
        root = QHBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(0)

        cover = QFrame()
        cover.setObjectName('Cover')
        cover.setFixedWidth(266)
        left = QVBoxLayout(cover)
        left.setContentsMargins(18, 24, 18, 22)
        brand = QHBoxLayout()
        brand.setSpacing(10)
        brand.addWidget(brand_mark())
        brand.addWidget(label('空间档案', 'BrandName'))
        brand.addStretch()
        left.addLayout(brand)
        left.addStretch(2)
        illustration = label('', 'CoverArt')
        illustration.setPixmap(archive_print())
        illustration.setAlignment(Qt.AlignmentFlag.AlignCenter)
        left.addWidget(illustration)
        left.addStretch(2)
        left.addWidget(label('QQ 空间历史归档', 'CoverCaption'))
        root.addWidget(cover)

        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_user_page())
        self.stack.addWidget(self._build_qr_page())
        root.addWidget(self.stack, 1)
        self._show_user_list()

    def _build_user_page(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(36, 26, 28, 20)
        lay.setSpacing(12)
        lay.addStretch(1)
        self.login_title = label('登录 QQ 空间', 'PageTitle')
        lay.addWidget(self.login_title)
        self.login_hint = label('', 'BodyHint')
        self.login_hint.setWordWrap(True)
        lay.addWidget(self.login_hint)
        self.user_scroll = QScrollArea()
        self.user_scroll.setWidgetResizable(True)
        self.user_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.user_scroll.setMaximumHeight(146)
        users = QWidget()
        self.users_box = QVBoxLayout(users)
        self.users_box.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.users_box.setContentsMargins(0, 0, 4, 0)
        self.users_box.setSpacing(5)
        self.user_scroll.setWidget(users)
        lay.addWidget(self.user_scroll)
        lay.addSpacing(6)
        self.qr_btn = button('扫码登录新账号', 'PrimaryBtn', self._to_qr, 'qr')
        self.qr_btn.setMinimumHeight(40)
        lay.addWidget(self.qr_btn)
        lay.addStretch(1)
        self.open_archive_button = button('打开离线归档', 'GhostBtn', self._open_archive, 'folder')
        lay.addWidget(self.open_archive_button)
        return page

    def _open_archive(self):
        folder = QFileDialog.getExistingDirectory(self, '选择包含 index.html 的离线备份文件夹')
        if not folder:
            return
        index = Path(folder) / 'index.html'
        if not index.is_file():
            QMessageBox.information(self, '无法打开', '所选文件夹里没有 index.html，请选择离线备份的根目录。')
        elif not QDesktopServices.openUrl(QUrl.fromLocalFile(str(index.resolve()))):
            QMessageBox.warning(self, '无法打开', '请在文件夹中双击 index.html。')

    def _build_qr_page(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(24, 14, 20, 12)
        lay.setSpacing(10)
        lay.addStretch()
        heading = label('手机 QQ 扫码', 'PageTitle')
        heading.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(heading)
        box = QFrame()
        box.setObjectName('QrBox')
        inset = QVBoxLayout(box)
        inset.setContentsMargins(12, 12, 12, 12)
        self.qr_lb = label('', 'BodyHint')
        self.qr_lb.setFixedSize(QR_SIZE, QR_SIZE)
        self.qr_lb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        inset.addWidget(self.qr_lb)
        lay.addWidget(box, 0, Qt.AlignmentFlag.AlignCenter)
        self.qr_status = label('', 'BodyHint')
        self.qr_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr_status.setWordWrap(True)
        lay.addWidget(self.qr_status)
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(button('返回账号列表', 'FlatBtn', self._back_to_users))
        actions.addWidget(button('刷新二维码', 'GhostBtn', self._refresh_qr))
        actions.addStretch()
        lay.addLayout(actions)
        lay.addStretch()
        return page

    def _show_user_list(self):
        try:
            users = self.service.load_saved_users()
            hint = ('选择已保存的账号，继续查看空间档案。' if users
                    else '用手机 QQ 扫码，归档你的说说、图片和留言。')
        except OSError:
            users = []
            hint = '暂时无法读取账号目录。你仍可以打开离线归档。'
        while self.users_box.count():
            self.users_box.takeAt(0).widget().deleteLater()
        for qq in users:
            account = button(f'QQ  {qq}', 'UserBtn',
                             lambda checked=False, number=qq: self._pick_user(number), 'account')
            self.users_box.addWidget(account)
        if users:
            rows = min(3, len(users))
            row_height = self.users_box.itemAt(0).widget().sizeHint().height()
            self.user_scroll.setFixedHeight(rows * row_height + (rows - 1) * self.users_box.spacing() + 4)
        self.user_scroll.setVisible(bool(users))
        self.login_title.setText('选择账号' if users else '登录 QQ 空间')
        self.login_hint.setText(hint)
        self.stack.setCurrentIndex(0)

    def _pick_user(self, qq):
        try:
            cookies = self.service.load_cookie(qq)
        except Exception as e:
            QMessageBox.warning(self, '读取失败', f'读取登录信息失败：{e}')
            return
        self.result_cookies = cookies
        self.accept()

    # ---------- 扫码 ----------
    def _to_qr(self):
        self.stack.setCurrentIndex(1)
        self._refresh_qr()

    def _back_to_users(self):
        if self._qr_worker:
            self._qr_worker.stop()
            self._qr_worker = None
        self._show_user_list()

    def _refresh_qr(self):
        if self._qr_worker:
            self._qr_worker.stop()
            self._qr_worker = None
        self.qr_lb.setText('正在获取…')
        self.qr_status.setText('正在连接 QQ 登录服务…')
        self._qr_worker = QrLoginWorker(self.service)
        self._workers.add(self._qr_worker)
        self._qr_worker.image_ready.connect(self._on_qr_image)
        self._qr_worker.status_changed.connect(self._on_qr_status)
        self._qr_worker.message.connect(self._on_qr_message)
        self._qr_worker.finished.connect(self._on_worker_finished)
        self._qr_worker.start()

    def _on_qr_image(self, image):
        if self.sender() is not self._qr_worker:
            return
        pm = QPixmap()
        if not pm.loadFromData(image):
            self._qr_worker.stop()
            self.qr_lb.setText('二维码加载失败')
            self.qr_status.setText('请点击「刷新二维码」重试。')
            return
        self.qr_lb.setPixmap(pm.scaled(QR_SIZE, QR_SIZE, Qt.AspectRatioMode.KeepAspectRatio,
                                       Qt.TransformationMode.FastTransformation))
        self.qr_status.setText('打开手机 QQ 扫一扫，在手机上确认登录。')

    def _on_qr_message(self, message):
        if self.sender() is self._qr_worker:
            self.qr_status.setText(message)

    def _on_qr_status(self, status):
        if self.sender() is not self._qr_worker:
            return
        if status == 'wait':
            self.qr_status.setText('打开手机 QQ 扫一扫，在手机上确认登录。')
        elif status == 'expired':
            self.qr_lb.setText('二维码已失效')
            self.qr_status.setText('请刷新二维码，再用手机 QQ 扫描。')
        elif status == 'cancel':
            self.qr_lb.setText('已取消登录')
            self.qr_status.setText('请刷新二维码，或返回选择其他账号。')
        elif status == 'error':
            self.qr_lb.setText('暂时无法登录')

    def _on_worker_finished(self):
        worker = self.sender()
        if worker is None:
            return
        self._workers.discard(worker)
        worker.deleteLater()
        if worker is not self._qr_worker:
            return
        cookies = getattr(worker, 'cookies', None)
        self._qr_worker = None
        if cookies:
            self.result_cookies = cookies
            self.accept()

    def done(self, result):
        for worker in self._workers:
            worker.stop()
        self._qr_worker = None
        super().done(result)
