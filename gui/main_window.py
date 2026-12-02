"""Browse, fetch and summarize a local QQ Space archive."""
import ast
from collections import Counter
from datetime import datetime
import os
from pathlib import Path
import platform
import re
import subprocess
import time

from PyQt6.QtCore import Qt, QTimer, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (QButtonGroup, QFileDialog, QFrame, QHBoxLayout, QLabel,
                             QMainWindow, QMessageBox, QProgressBar, QScrollArea, QSizePolicy, QVBoxLayout, QWidget)

from gui.archive_media import ArchiveMedia
from gui.record_merge import read_archive
from gui.archive_ui import brand_mark, button, glyph, label
from gui.backup_worker import BackupWorker
import util.ConfigUtil as Config
from gui.image_loader import ImageLoader
from gui.logger import get_logger
from gui.moment_widget import MomentWidget, make_circle
from gui.workers import FetchWorker

log = get_logger('main')

TABS = ['全部', '说说', '转发', '留言', '其他']
RENDER_BATCH = 20  # 每次滚动加载条数



SECTIONS = {
    '全部': ('全部动态', 'all'),
    '说说': ('我的说说', 'note'),
    '转发': ('转发', 'forward'),
    '留言': ('留言', 'comment'),
    '其他': ('其他动态', 'other'),
    '统计': ('归档统计', 'stats'),
}


class MainWindow(QMainWindow):

    def __init__(self, service, cookies, uin, nickname, parent=None):
        super().__init__(parent)
        self.service = service
        self.cookies = cookies
        self.uin = uin
        self.nickname = nickname
        self.texts = []
        self.tab_data = {t: [] for t in TABS}
        self._fetch_worker = None
        self._backup_worker = None
        self._result_path = None
        self._counts = {}
        # 分批渲染状态
        self._pending_moments = []
        self._rendered = 0
        self._current_tab = '全部'
        self._render_batch = RENDER_BATCH
        self._shown = False      # 窗口是否已显示（显示前布局高度无效，禁止自动补载）

        self.setWindowTitle(f'空间档案 · {self.nickname}')
        self.resize(1080, 720)
        self.setMinimumSize(800, 500)
        self._fit_screen()
        self._build_ui()
        self._after_login()
        t0 = time.time()
        self.load_local_data()
        log.info('加载本地数据完成，耗时 %.2fs，共 %d 条', time.time() - t0, len(self.texts))
        self.apply_tab('全部')

    def _fit_screen(self):
        """按屏幕可用区域自适应窗口尺寸，避免小屏/高 DPI 下底部被裁。"""
        try:
            from PyQt6.QtGui import QGuiApplication
            screen = QGuiApplication.primaryScreen()
            if screen is None:
                return
            geo = screen.availableGeometry()
            w = min(1080, geo.width() - 32)
            h = min(720, geo.height() - 64)
            if w >= 800 and h >= 500:
                self.resize(w, h)
        except Exception:
            pass

    def showEvent(self, ev):
        super().showEvent(ev)
        self._shown = True
        # 显示后布局高度有效，若内容不足视口则自动补载
        QTimer.singleShot(50, self._fill_viewport)

    # ================= UI 构建 =================
    def _build_ui(self):
        central = QWidget()
        central.setObjectName('Workspace')
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(0)
        root.addWidget(self._build_sidebar())

        workspace = QWidget()
        main = QVBoxLayout(workspace)
        main.setContentsMargins(24, 0, 10, 0)
        main.setSpacing(0)
        toolbar = QFrame()
        toolbar.setObjectName('Toolbar')
        actions = QHBoxLayout(toolbar)
        actions.setContentsMargins(0, 6, 0, 15)
        self.page_title = label('', 'PageTitle')
        actions.addWidget(self.page_title)
        actions.addStretch()
        actions.addWidget(button('打开目录', 'GhostBtn', self.open_result_dir, 'folder'))
        self.backup_button = button('离线备份', 'GhostBtn', self.start_backup)
        actions.addWidget(self.backup_button)
        self.fetch_button = button('获取数据', 'PrimaryBtn', self.start_fetch, 'download')
        actions.addWidget(self.fetch_button)
        main.addWidget(toolbar)
        self.page_detail = label('', 'BodyHint')
        self.page_detail.setContentsMargins(0, 13, 0, 12)
        main.addWidget(self.page_detail)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.flow_container = QWidget()
        self.flow_layout = QVBoxLayout(self.flow_container)
        self.flow_layout.setContentsMargins(0, 0, 7, 8)
        self.flow_layout.setSpacing(12)
        self.flow_layout.addStretch(1)
        self.scroll.setWidget(self.flow_container)
        self.scroll.verticalScrollBar().valueChanged.connect(self._on_scroll)
        main.addWidget(self.scroll, 1)
        main.addWidget(self._build_statusbar())
        root.addWidget(workspace, 1)

    def _build_sidebar(self):
        side = QFrame()
        side.setObjectName('Sidebar')
        side.setFixedWidth(208)
        lay = QVBoxLayout(side)
        lay.setContentsMargins(13, 20, 13, 12)
        lay.setSpacing(3)
        brand = QHBoxLayout()
        brand.setContentsMargins(5, 0, 0, 0)
        brand.setSpacing(10)
        brand.addWidget(brand_mark())
        titles = QVBoxLayout()
        titles.setSpacing(0)
        titles.addWidget(label('空间档案', 'BrandName'))
        titles.addWidget(label('QQ 空间历史归档', 'Footnote'))
        brand.addLayout(titles, 1)
        lay.addLayout(brand)
        lay.addSpacing(24)
        self.nav_group = QButtonGroup(self)
        self.nav_buttons = {}
        for tab, (text, icon) in SECTIONS.items():
            if tab == '统计':
                lay.addSpacing(10)
                lay.addWidget(self._divider())
                lay.addSpacing(6)
            nav = button('', 'NavItem', lambda checked=False, target=tab: self.apply_tab(target))
            nav.setAccessibleName(text)
            nav.setCheckable(True)
            nav.setFixedHeight(37)
            row = QHBoxLayout(nav)
            row.setContentsMargins(10, 0, 11, 0)
            row.setSpacing(10)
            mark = label('', 'NavIcon')
            mark.setPixmap(glyph(icon, 16))
            row.addWidget(mark)
            row.addWidget(label(text, 'NavLabel'), 1)
            if tab != '统计':
                count = label('', 'NavCount')
                self._counts[tab] = count
                row.addWidget(count)
            for child in nav.findChildren(QLabel):
                child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self.nav_group.addButton(nav)
            self.nav_buttons[tab] = nav
            lay.addWidget(nav)
        lay.addStretch(1)
        lay.addWidget(self._divider())
        account = QHBoxLayout()
        account.setContentsMargins(4, 9, 0, 4)
        account.setSpacing(8)
        self.avatar = label('', 'AccountAvatar')
        self.avatar.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.avatar.setFixedSize(32, 32)
        self.avatar.setPixmap(glyph('account', 18))
        account.addWidget(self.avatar)
        details = QVBoxLayout()
        details.setSpacing(1)
        self.side_name = label(self.nickname, 'AccountName')
        self.side_name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        details.addWidget(self.side_name)
        details.addWidget(label(f'QQ {self.uin}', 'Footnote'))
        account.addLayout(details, 1)
        lay.addLayout(account)
        lower = QHBoxLayout()
        lower.addWidget(button('关于', 'FlatBtn', self._about))
        lower.addStretch()
        lower.addWidget(button('退出登录', 'FlatBtn', self._logout))
        lay.addLayout(lower)
        return side

    @staticmethod
    def _divider():
        line = QFrame()
        line.setObjectName('Divider')
        line.setFixedHeight(1)
        return line

    def _about(self):
        QMessageBox.about(self, '关于空间档案',
                          'QQ 空间历史归档工具<br>GetQzonehistory · ll0v0ll<br><br>'
                          '<a href="https://github.com/ll0v0ll">GitHub 主页</a> · '
                          '<a href="mailto:chaiyzh@126.com">联系作者</a>')

    def _build_statusbar(self):
        bar = QFrame()
        bar.setObjectName('StatusBar')
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(0, 8, 0, 2)
        self.status_text = label('就绪', 'Footnote')
        self.status_text.setWordWrap(True)
        self.status_text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lay.addWidget(self.status_text, 1)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setFixedWidth(128)
        self.progress.hide()
        lay.addWidget(self.progress)
        return bar

    def _after_login(self):
        self._result_path = os.path.join(Config.result_path, self.uin)
        loader = ImageLoader.instance()
        loader.loaded.connect(self._on_nav_avatar)
        loader.avatar(self.uin)

    def _on_nav_avatar(self, key, pixmap):
        if key == f'avatar:{self.uin}' and not pixmap.isNull():
            self.avatar.setPixmap(make_circle(pixmap, 32))

    def load_local_data(self):
        """从本地导出目录读取已有数据。"""
        base = Path(self._result_path)
        try:
            rows = read_archive(base, self.uin)
            for row in rows:
                row[3] = self._parse_list(row[3])
                row[6] = self._parse_list(row[6])
            self.texts = rows
        except Exception as e:
            log.error('读取本地数据失败: %s', type(e).__name__)
            self.status_text.setText('未能读取本地归档，请检查归档目录中的文件。')
        self.media = ArchiveMedia(self.uin, base, self.texts)
        self._classify()
        self._update_stats()

    def _classify(self):
        """按 main.py 规则分类。"""
        self.tab_data = {t: [] for t in TABS}
        for item in self.texts:
            item_text = str(item[1])
            source = item[5] if len(item) > 5 else ''
            if source in ('留言板', '自己', '他人'):
                tab = {'留言板': '留言', '自己': '说说', '他人': '其他'}[source]
            elif self.nickname in item_text:
                tab = '说说'
                if '留言' in item_text:
                    tab = '留言'
                elif '转发' in item_text:
                    tab = '转发'
            else:
                tab = '其他'
            self.tab_data[tab].append(item)
        self.tab_data['全部'] = self.texts

    def _update_stats(self):
        for tab, count in self._counts.items():
            count.setText(str(len(self.tab_data[tab])))

    def apply_tab(self, name):
        self._current_tab = name
        self.nav_buttons[name].setChecked(True)
        self.page_title.setText(SECTIONS[name][0])
        if name == '统计':
            self.page_detail.setText('当前账号在这台电脑上保存的记录')
            self._render_stats_page()
        else:
            data = self.tab_data[name]
            self.page_detail.setText(f'{len(data):,} 条记录')
            self._render_moments(data)
        self.scroll.verticalScrollBar().setValue(0)

    def _wipe_layout(self, lay):
        """递归销毁 layout 内所有子项（widget / 子 layout / spacer）。

        统计页用 insertLayout 插入的 QHBoxLayout 项，若只 takeAt 不销毁，
        其中 widget 仍挂在布局上继续渲染，反复切换导航会叠加出重复内容。
        """
        if lay is None:
            return
        while lay.count():
            item = lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)      # 立即脱离可见树（不依赖事件循环）
                w.deleteLater()
                continue
            sub = item.layout()
            if sub is not None:
                self._wipe_layout(sub)
                sub.setParent(None)
                sub.deleteLater()

    def _clear_flow(self):
        self._pending_moments = []
        self._rendered = 0
        while self.flow_layout.count() > 1:  # 保留底部 stretch
            item = self.flow_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
                continue
            sub = item.layout()
            if sub is not None:
                self._wipe_layout(sub)
                sub.setParent(None)
                sub.deleteLater()

    def _render_moments(self, data):
        self._clear_flow()
        if not data:
            self._render_empty_card()
            return
        self._pending_moments = list(data)
        self._load_more()

    def _render_empty_card(self):
        empty = QFrame()
        empty.setObjectName('EmptyState')
        empty.setMinimumHeight(215)
        lay = QVBoxLayout(empty)
        lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.setSpacing(10)
        mark = label('', 'EmptyIcon')
        mark.setPixmap(glyph('archive', 32, '#696860'))
        lay.addWidget(mark, 0, Qt.AlignmentFlag.AlignHCenter)
        title = '还没有归档记录' if not self.texts else '这个分类暂无记录'
        hint = '点击右上角的「获取数据」，开始第一次归档。' if not self.texts else '可以从左侧切换到其他分类。'
        lay.addWidget(label(title, 'SectionTitle'), 0, Qt.AlignmentFlag.AlignHCenter)
        lay.addWidget(label(hint, 'BodyHint'), 0, Qt.AlignmentFlag.AlignHCenter)
        self.flow_layout.insertWidget(0, empty)

    def _load_more(self):
        """渲染下一批说说卡片。"""
        start = self._rendered
        end = min(start + self._render_batch, len(self._pending_moments))
        if start >= end:
            return
        if start:
            old_tip = self.flow_layout.takeAt(self.flow_layout.count() - 2).widget()
            old_tip.hide()
            old_tip.deleteLater()
        for i in range(start, end):
            card = self._make_moment_card(self._pending_moments[i])
            if card is not None:
                # 插入到底部 stretch 之前
                self.flow_layout.insertWidget(self.flow_layout.count() - 1, card)
        self._rendered = end
        # 提示条
        tip = QLabel('', self)
        tip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        tip.setObjectName('Footnote')
        if self._rendered < len(self._pending_moments):
            tip.setText(f'已加载 {self._rendered}/{len(self._pending_moments)} 条，'
                        '滚动加载更多…')
        else:
            tip.setText(f'已全部加载（共 {self._rendered} 条）')
        self.flow_layout.insertWidget(self.flow_layout.count() - 1, tip)
        log.debug('分批渲染: %d-%d / %d', start, end, len(self._pending_moments))
        # 若当前内容高度不足以填满视口（例如卡片较矮），继续加载下一批
        QTimer.singleShot(0, self._fill_viewport)

    def _fill_viewport(self):
        if not self._shown:
            return
        if not self._pending_moments:
            return
        if self._rendered >= len(self._pending_moments):
            return
        # 内容高度不足以填满视口时，继续加载下一批
        if self.flow_container.height() < self.scroll.viewport().height():
            self._load_more()

    def _make_moment_card(self, item):
        try:
            time_str = str(item[0])
            content = str(item[1])
            comments = self._parse_list(item[3]) if len(item) > 3 else []
            like_count = 0
            likers = []
            if len(item) > 4:
                try:
                    like_count = int(item[4] or 0)
                except (TypeError, ValueError):
                    like_count = 0
            if len(item) > 6 and isinstance(item[6], (list, tuple)):
                likers = [str(x) for x in item[6] if x]
            media = self.media.for_row(item)
            groups = [group for group in media['images'] if group]
            img_links = [group[0] for group in groups]
        except Exception as e:
            log.warning('说说数据解析失败: %s', e)
            return None
        return MomentWidget(time_str, content, img_links, comments,
                            self.uin, self.nickname, self,
                            likers=likers, like_count=like_count,
                            pics_all=groups, media=media, archive_dir=self._result_path)

    def _on_scroll(self, value):
        """滚动到底部附近时加载下一批。"""
        if not self._pending_moments:
            return
        if self._rendered >= len(self._pending_moments):
            return
        bar = self.scroll.verticalScrollBar()
        if bar.maximum() == 0 or value >= bar.maximum() - 400:
            self._load_more()
    @staticmethod
    def _parse_list(v):
        if isinstance(v, str) and v.strip():
            try:
                value = ast.literal_eval(v)
                return value if isinstance(value, list) else []
            except Exception:
                return []
        if isinstance(v, list):
            return v
        return []

    # ================= 仪表盘（数据统计页） =================
    @staticmethod
    def _dir_size(path):
        total = 0
        if os.path.exists(path):
            for root, _, files in os.walk(path):
                for f in files:
                    try:
                        total += os.path.getsize(os.path.join(root, f))
                    except OSError:
                        pass
        return total

    @staticmethod
    def _fmt_size(size):
        if size < 1024 * 1024:
            return f'{size / 1024:.1f} KB'
        return f'{size / 1024 / 1024:.1f} MB'

    def _count_local_images(self):
        pic_path = os.path.join(self._result_path or '', 'pic')
        if not os.path.exists(pic_path):
            return 0
        return len([f for f in os.listdir(pic_path)
                    if f.lower().endswith(('.jpg', '.jpeg', '.png', '.gif'))])

    def _render_stats_page(self):
        self._clear_flow()
        texts = self.tab_data['全部']
        comments = [c for row in texts if len(row) > 3 for c in self._parse_list(row[3])]
        likes = sum(int(float(row[4])) for row in texts
                    if len(row) > 4 and re.fullmatch(r'\d+(?:\.0+)?', str(row[4])))
        cache = os.path.join(Config.fetch_path, self.uin)
        space = self._dir_size(self._result_path) + self._dir_size(cache)
        summary = QFrame()
        summary.setObjectName('Summary')
        metrics = QHBoxLayout(summary)
        metrics.setContentsMargins(18, 16, 18, 16)
        metrics.setSpacing(8)
        for caption, value in [('动态', len(texts)), ('图片', self._count_local_images()),
                               ('评论', len(comments)), ('获赞', likes), ('本地占用', self._fmt_size(space))]:
            column = QVBoxLayout()
            column.setSpacing(4)
            column.addWidget(label(caption, 'Footnote'))
            column.addWidget(label(str(value), 'Metric'))
            metrics.addLayout(column, 1)
        self.flow_layout.insertWidget(0, summary)

        def section(title):
            panel = QFrame()
            panel.setObjectName('ReportSection')
            layout = QVBoxLayout(panel)
            layout.setContentsMargins(15, 13, 15, 15)
            layout.setSpacing(9)
            layout.addWidget(label(title, 'SectionTitle'))
            return panel, layout

        def breakdown(title, entries):
            panel, layout = section(title)
            maximum = max((n for _, n in entries), default=1)
            for name, value in entries:
                row = QHBoxLayout()
                name_label = label(str(name), 'BreakdownLabel')
                name_label.setToolTip(str(name))
                name_label.setFixedWidth(72)
                row.addWidget(name_label)
                chart = QProgressBar()
                chart.setObjectName('Distribution')
                chart.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
                chart.setMinimumWidth(12)
                chart.setTextVisible(False)
                chart.setRange(0, maximum)
                chart.setValue(value)
                chart.setFixedHeight(5)
                row.addWidget(chart, 1)
                count = label(str(value), 'Footnote')
                count.setMinimumWidth(30)
                count.setAlignment(Qt.AlignmentFlag.AlignRight)
                row.addWidget(count)
                layout.addLayout(row)
            layout.addStretch(1)
            return panel

        years = Counter(str(row[0])[:4] for row in texts if str(row[0])[:4].isdigit())
        people = Counter(str(c[2]) for c in comments if isinstance(c, (tuple, list)) and len(c) > 2 and c[2])
        sources = Counter(str(row[5]) if len(row) > 5 and row[5] else '历史消息' for row in texts)
        groups = QHBoxLayout()
        if years:
            groups.addWidget(breakdown('按年份分布', sorted(years.items(), reverse=True)), 1)
        if people:
            groups.addWidget(breakdown('评论互动排行', people.most_common(8)), 1)
        if groups.count():
            self.flow_layout.insertLayout(self.flow_layout.count() - 1, groups)
        if sources:
            self.page_detail.setText('来源分布　' + '　·　'.join(f'{name} {n}' for name, n in sources.most_common()))

        if texts:
            recent, layout = section('最近动态')
            for row in sorted(texts, key=lambda row: str(row[0]), reverse=True)[:5]:
                entry = QHBoxLayout()
                entry.addWidget(label(str(row[0]), 'Footnote'))
                excerpt = re.sub(r'\[em\].*?\[/em\]', '[表情]', str(row[1]))
                preview = label(' '.join(excerpt.split())[:64], 'PreviewText')
                preview.setWordWrap(True)
                entry.addWidget(preview, 1)
                layout.addLayout(entry)
            self.flow_layout.insertWidget(self.flow_layout.count() - 1, recent)

        exports, layout = section('已导出文件')
        files = []
        if os.path.isdir(self._result_path):
            with os.scandir(self._result_path) as entries:
                files = sorted(f.name for f in entries if f.is_file())
        for filename in files or ['归档完成后，导出的文件会列在这里。']:
            item = label(filename, 'BodyHint')
            item.setWordWrap(True)
            item.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(item)
        self.flow_layout.insertWidget(self.flow_layout.count() - 1, exports)

    def update_nickname(self, nickname):
        """登录后异步获取到真实昵称时刷新界面并重新分类。"""
        nickname = (nickname or '').strip()
        if not nickname or nickname == self.nickname:
            return
        log.info('更新昵称: %s -> %s', self.nickname, nickname)
        self.nickname = nickname
        self.side_name.setText(nickname)
        self.setWindowTitle(f'空间档案 · {nickname}')
        self._classify()
        self._update_stats()
        self.apply_tab(self._current_tab)

    # ================= 交互 =================
    def _busy(self):
        return any(worker and worker.isRunning() for worker in
                   (self._fetch_worker, self._backup_worker))

    def closeEvent(self, event):
        if self._busy():
            event.ignore()
            self.status_text.setText('任务进行中，结束后可关闭窗口。离线备份可点击「取消备份」。')
        else:
            super().closeEvent(event)

    def start_backup(self):
        if self._backup_worker and self._backup_worker.isRunning():
            self._backup_worker.requestInterruption()
            self.backup_button.setEnabled(False)
            self.status_text.setText('正在取消备份…')
            return
        if self._busy():
            return
        if not self.texts:
            QMessageBox.information(self, '离线备份', '这个账号还没有本地动态，请先获取数据。')
            return
        parent_dir = QFileDialog.getExistingDirectory(self, '选择离线备份的保存位置')
        if not parent_dir:
            return
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        destination = Path(parent_dir) / f'空间档案-{self.uin}-{stamp}'
        self._backup_worker = BackupWorker(self.uin, self._result_path, destination, self)
        self._backup_worker.progress.connect(self._on_progress)
        self._backup_worker.ready.connect(self._on_backup_done)
        self._backup_worker.failed.connect(self._on_backup_failed)
        self._backup_worker.cancelled.connect(self._on_backup_cancelled)
        self.fetch_button.setEnabled(False)
        self.backup_button.setText('取消备份')
        self._on_progress('正在整理离线备份…', 0)
        self.progress.show()
        self._backup_worker.start()

    def _restore_actions(self):
        self.fetch_button.setEnabled(True)
        self.backup_button.setText('离线备份')
        self.backup_button.setEnabled(True)
        self.progress.hide()

    def _on_backup_done(self, result):
        self._restore_actions()
        details = (f"共 {result['records']} 条动态。媒体按引用计，已保存 {result['saved']} 项，"
                   f"仅封面 {result['cover_only']} 项，缺失 {result['missing']} 项，"
                   f"未验证 {result['unverified']} 项。")
        self.status_text.setText(details)
        path = Path(result['path'])
        answer = QMessageBox.question(self, '离线备份完成',
                                      f'{details}\n\n备份位置\n{path}\n\n现在打开离线归档吗？')
        if answer == QMessageBox.StandardButton.Yes:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str((path / 'index.html').resolve())))

    def _on_backup_cancelled(self):
        self._restore_actions()
        self.status_text.setText('备份已取消。')

    def _on_backup_failed(self, message):
        self._restore_actions()
        self.status_text.setText('离线备份失败')
        QMessageBox.warning(self, '离线备份失败', message)

    def start_fetch(self):
        if self._busy():
            return
        log.info('开始抓取数据')
        self.fetch_button.setEnabled(False)
        self.backup_button.setEnabled(False)
        self.progress.setValue(0)
        self.progress.show()
        self.status_text.setText('正在获取数据…')
        self._fetch_worker = FetchWorker(self.service, self.cookies, self.nickname, self)
        self._fetch_worker.progress.connect(self._on_progress)
        self._fetch_worker.finished_ok.connect(self._on_fetch_done)
        self._fetch_worker.failed.connect(self._on_fetch_failed)
        self._fetch_worker.start()

    def _on_progress(self, text, percent):
        self.status_text.setText(text)
        self.progress.setValue(max(0, min(100, percent)))

    def _on_fetch_done(self, cookies, result_path, stats):
        self._restore_actions()
        channels = {'history': '历史消息', 'moments': '可见说说', 'feeds': '动态流'}
        pending = []
        for key, report in stats.get('sync_report', {}).items():
            if report.get('complete') is False or report.get('pending_pages') or report.get('error'):
                pages = report.get('pending_pages', 0)
                detail = '尚未核实全部页数'
                if pages and key != 'feeds' and report.get('total') is not None:
                    detail = f'有 {pages} 页待补抓'
                pending.append(f'{channels.get(key, key)}{detail}')
        title = '部分数据待补抓' if pending else '同步完成'
        changes = stats['archive_changes']
        summary = f"新增 {changes['added']} 条，更新 {changes['updated']} 条，"
        if changes.get('merged_duplicates'):
            summary += f"合并旧档重复记录 {changes['merged_duplicates']} 条，"
        summary += f"本地共 {changes['total']} 条动态。"
        if pending:
            summary += '\n' + '，'.join(pending) + '。下次获取时会继续。'
        if stats.get('html_error'):
            summary += '\n本地记录已保存，本次未能生成说说网页版。'
            if not pending:
                title = '网页版导出未完成'
        self.status_text.setText(summary)
        log.info('抓取完成: %s', stats)
        self._result_path = result_path
        self.load_local_data()
        self.apply_tab('全部')
        QMessageBox.information(self, title, f'{summary}\n\n归档目录\n{result_path}')

    def _on_fetch_failed(self, msg):
        self._restore_actions()
        self.status_text.setText('获取失败')
        log.error('抓取失败: %s', msg)
        QMessageBox.warning(self, '获取失败', msg)

    def open_result_dir(self):
        path = self._result_path
        if not path or not os.path.exists(path):
            QMessageBox.information(self, '提示', '结果目录尚未生成，请先开始获取数据')
            return
        if platform.system() == 'Windows':
            os.startfile(path)  # noqa
        elif platform.system() == 'Darwin':
            subprocess.Popen(['open', path])
        else:
            subprocess.Popen(['xdg-open', path])

    def _logout(self):
        if self._busy():
            self.status_text.setText('当前任务结束后可以切换账号。')
            return
        ret = QMessageBox.question(self, '退出登录', '确定要退出当前账号吗？')
        if ret == QMessageBox.StandardButton.Yes:
            from PyQt6.QtWidgets import QApplication
            QApplication.instance().exit(100)  # 特殊退出码触发重新登录
