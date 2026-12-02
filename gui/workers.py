# -*- coding: utf-8 -*-
"""后台工作线程：登录轮询、抓取导出。通过 Qt 信号与界面通信。"""
import threading
import time
from pathlib import Path

from PyQt6.QtCore import QObject, QThread, QLockFile, pyqtSignal

from gui.logger import get_logger
from gui.record_merge import merge_archive, merge_channels, read_archive, write_archive
import util.ConfigUtil as Config

log = get_logger('worker')


class QrLoginWorker(QObject):
    """Keep QR requests off the UI thread, including during refresh and shutdown."""

    image_ready = pyqtSignal(bytes)
    status_changed = pyqtSignal(str)
    message = pyqtSignal(str)
    finished = pyqtSignal()

    def __init__(self, service):
        super().__init__()
        self.service = service
        self.cookies = None
        self._cancelled = threading.Event()

    def start(self):
        threading.Thread(target=self._run, name='qr-login', daemon=True).start()

    def stop(self):
        self._cancelled.set()

    def _run(self):
        try:
            signature, image = self.service.request_qr_image()
            if self._cancelled.is_set():
                return
            if not signature or not image:
                raise ValueError('登录服务未返回完整二维码')
            self.image_ready.emit(image)
            while not self._cancelled.is_set():
                status, data = self.service.poll_qr_login(signature)
                if self._cancelled.is_set():
                    return
                self.status_changed.emit(status)
                if status == 'success':
                    self.cookies = data
                elif status == 'error':
                    self.message.emit('登录服务暂时不可用，请刷新二维码重试。')
                if status != 'wait' or self._cancelled.wait(3):
                    return
        except Exception as error:
            log.warning('获取登录二维码失败: %s', type(error).__name__)
            if not self._cancelled.is_set():
                self.status_changed.emit('error')
                self.message.emit('连接 QQ 登录服务失败，请检查网络后刷新。')
        finally:
            self.finished.emit()


class FetchWorker(QThread):
    """抓取并导出 QQ 空间数据的后台线程。"""

    progress = pyqtSignal(str, int)        # (说明文字, 百分比)
    finished_ok = pyqtSignal(object, object, object)   # (cookies, 结果目录, 统计)
    failed = pyqtSignal(str)

    def __init__(self, service, cookies, nickname, parent=None):
        super().__init__(parent)
        self.service = service
        self.cookies = cookies
        self.nickname = nickname

    def _emit(self, text, percent):
        self.progress.emit(text, percent)

    def run(self):
        t_start = time.time()
        lock = None
        log.info('开始抓取: 获取消息总数...')
        try:
            # 先校验登录态：QQ 登录会话可能已被挤出（如手机端登录），
            # 失效时立即给出明确提示，避免空等抓取失败
            self._emit('正在校验登录态...', 1)
            try:
                info = self.service.get_user_info(self.cookies)
                uin = self.service._clean_uin(self.cookies.get('uin'))
                if not (info or {}).get(uin):
                    raise RuntimeError('接口未返回本账号信息')
            except Exception as e:
                log.warning('登录态校验失败: %s', type(e).__name__)
                self.failed.emit('未能向 QQ 确认登录状态。请检查网络后重试；'
                                 '如果登录已过期，可退出账号并重新扫码。本地档案仍可查看。')
                return
            result_dir = Path(Config.result_path) / uin
            result_dir.mkdir(parents=True, exist_ok=True)
            lock = QLockFile(str(result_dir / '.sync.lock'))
            lock.setStaleLockTime(0)
            if not lock.tryLock():
                self.failed.emit('此账号已有同步任务，请等它完成后再试。')
                return
            previous = read_archive(result_dir, uin)
            self.service.sync_report = {}
            history, all_friends, count = [], [], 0
            moments, feeds = [], []

            def channel_error(channel, title, exc, percent):
                message = f'{title}获取中断（{type(exc).__name__}）'
                report = self.service.sync_report.setdefault(channel, {})
                report.update(complete=False, error=message,
                              pending_pages=max(1, report.get('pending_pages', 0) or 0))
                log.warning(message)
                self._emit(message, percent)

            self._emit('正在获取历史消息...', 2)
            try:
                history, all_friends, count = self.service.fetch_history_messages(
                    self.cookies, None, self._emit)
            except Exception as error:
                channel_error('history', '历史消息', error, 5)

            self._emit('获取全部未删除说说...', 50)
            try:
                moments = self.service.get_visible_moments(self.cookies, self._emit) or []
            except Exception as error:
                channel_error('moments', '可见说说', error, 50)

            if Config.feeds_channel:
                self._emit('获取动态流（增强通道）...', 58)
                try:
                    feeds_est = max(count or 0, len(moments), 50) * 2
                    feeds = self.service.fetch_all_feeds(self.cookies, self._emit, feeds_est)
                except Exception as error:
                    channel_error('feeds', '动态流', error, 58)

            current = merge_channels(history=history, visible=moments, feeds=feeds)
            records, changes = merge_archive(previous, current)
            if not records:
                self.failed.emit('未获取到任何数据。请检查登录状态及该账号的可见内容后重试。')
                return

            self._emit('正在导出 Excel 与 HTML...', 98)
            # The Excel writer replaces picture references and serializes media in each row.
            result_path, stats = self.service.save_results(
                self.cookies, [row.copy() for row in records], all_friends, self.nickname, self._emit)
            write_archive(result_dir, records)
            stats['archive_changes'] = changes
            stats['sync_report'] = self.service.sync_report
            self._emit('导出完成', 100)
            log.info('导出完成: %s，耗时 %.1fs', stats, time.time() - t_start)
            self.finished_ok.emit(self.cookies, result_path, stats)
        except Exception as e:
            log.error('抓取过程发生异常: %s', e, exc_info=True)
            self.failed.emit(f'抓取过程发生异常: {e}')

        finally:
            if lock is not None and lock.isLocked():
                lock.unlock()
