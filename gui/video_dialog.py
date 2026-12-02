from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtMultimedia import QAudioOutput, QMediaPlayer
from PyQt6.QtMultimediaWidgets import QVideoWidget
from PyQt6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from gui.archive_media import web_url


class VideoDialog(QDialog):
    """Play a recorded media URL; keep the original viewing page available on errors."""

    def __init__(self, video, parent=None):
        super().__init__(parent)
        self.setWindowTitle('空间视频')
        self.resize(680, 450)
        layout = QVBoxLayout(self)
        view = QVideoWidget()
        layout.addWidget(view, 1)
        self.status = QLabel('正在连接视频…')
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        controls = QHBoxLayout()
        self.toggle = QPushButton('暂停')
        controls.addWidget(self.toggle)
        controls.addStretch()
        page = web_url(video.get('page')) or web_url(video.get('url'))
        if page:
            open_page = QPushButton('在浏览器中打开')
            open_page.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(page)))
            controls.addWidget(open_page)
        layout.addLayout(controls)
        self.audio = QAudioOutput(self)
        self.player = QMediaPlayer(self)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(view)
        self.player.playbackStateChanged.connect(self._update_state)
        self.player.errorOccurred.connect(self._show_error)
        self.toggle.clicked.connect(self._toggle)
        self.player.setSource(QUrl(web_url(video['url'])))
        self.player.play()

    def _toggle(self):
        if self.player.isPlaying():
            self.player.pause()
        else:
            self.player.play()

    def _update_state(self, state):
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self.toggle.setText('暂停' if playing else '播放')
        if playing:
            self.status.clear()

    def _show_error(self, *_):
        self.status.setText('无法播放这个地址。链接可能已过期，也可以尝试在浏览器中打开。')

    def done(self, result):
        self.player.stop()
        super().done(result)

