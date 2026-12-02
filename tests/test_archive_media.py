"""Offline regression tests for historical media and the Qt content path."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from PIL import Image
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import QApplication

from gui.archive_media import ArchiveMedia, links, missing_image, video_metadata, visible_record
from gui.image_loader import ImageLoader
from gui.moment_widget import ClickableImage, MomentWidget, resolve_image_path
from gui.services import QzoneService
from util import ConfigUtil as Config


class ArchiveMediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_legacy_media(self):
        archive = {'created_time': 1, 'uin': '100001', 'name': '甲', 'content': '转发',
                   'rt_con': {'content': '原文'}, 'rt_uinname': '乙',
                   'pic': [{'url1': '//example.com/small', 'url3': 'https://example.com/full'}],
                   'video': [{'url1': 'https://qzonestyle.gtimg.cn/qzone/app/video/res/404_16x9.png',
                              'url3': 'https://qzonestyle.gtimg.cn/qzone/app/video/res/404_16x9.mp4',
                              'url2': 'http://http://user.qzone.qq.com/123/qzvideo/abc'}]}
        key, media = visible_record(archive)
        self.assertEqual(media['repost'], '原文')
        self.assertEqual(media['images'], [['https://example.com/full', 'https://example.com/small']])
        self.assertTrue(media['videos'][0]['missing'])
        self.assertFalse(media['videos'][0]['url'])
        self.assertEqual(media['videos'][0]['page'], 'http://user.qzone.qq.com/123/qzvideo/abc')
        self.assertEqual(video_metadata({'url3':'https://example.com/clip.mp4?token=abc'})['url'],
                         'https://example.com/clip.mp4?token=abc')
        self.assertEqual(links('https://example.com/p?a=b,c,//example.com/second'),
                         ['https://example.com/p?a=b,c', '//example.com/second'])
        with tempfile.TemporaryDirectory() as tmp, patch.object(Config, 'fetch_path', tmp):
            base = Path(tmp) / '100001'
            base.mkdir()
            (base / 'qzone_moments_all.json').write_text(json.dumps({'msglist':[archive]}), encoding='utf-8')
            index = ArchiveMedia('100001', base, [])
            self.assertEqual(index.for_row([*key, ''])['author'], '100001')
            self.assertFalse(index.for_row(['other time', key[1], '']).get('author'))

    def test_photo_and_cached_repeated_comment_avatars(self):
        image = QPixmap(30, 24)
        image.fill()
        cell = ClickableImage(40)
        cell.set_pix(image)
        self.assertFalse(cell.pixmap().isNull())
        self.assertTrue(resolve_image_path('pic/test.jpg', 'account').endswith(str(Path('account/pic/test.jpg'))))
        loader = ImageLoader.instance()
        def avatar(number):
            loader.loaded.emit('avatar:' + number, image)
        with patch.object(loader, 'avatar', side_effect=avatar):
            widget = MomentWidget('2020', '甲：正文', [], [['', '1', '乙', '100002'], ['', '2', '乙', '100002']],
                                  '100001', '甲', media={'author':'100001'})
        self.assertFalse(widget.avatar.pixmap().isNull())
        self.assertTrue(all(not avatar.pixmap().isNull() for avatar in widget._comment_avatars['100002']))

    def test_post_id_selects_its_own_media_even_for_identical_captions(self):
        posts = [dict(tid=key, uin='100001', name='甲', content='同一句话', created_time=1700000000,
                      pic=[{'url': 'https://example.com/' + key}]) for key in ['A', 'B']]
        with tempfile.TemporaryDirectory() as tmp, patch.object(Config, 'fetch_path', tmp):
            base = Path(tmp) / '100001'
            base.mkdir()
            (base / 'qzone_moments_all.json').write_text(json.dumps({'msglist': posts}), encoding='utf-8')
            index = ArchiveMedia('100001', base, [])
            key, _ = visible_record(posts[0])
            for tid in ['A', 'B', 'unrelated']:
                media = index.for_row([*key, '', [], 0, '', [], {'author': '100001', 'tid': tid}])
                expected = [] if tid == 'unrelated' else [['https://example.com/' + tid]]
                self.assertEqual(media['images'], expected)

    def test_export_handles_placeholder_and_preserves_local_media(self):
        gif = b'GIF89a\x54\x01\x40\x01' + bytes(2028)
        self.assertTrue(missing_image(gif))
        valid = io.BytesIO()
        Image.new('RGB', (8, 10)).save(valid, 'PNG')
        class Response:
            status_code = 200
            def __init__(self, data):
                self.content = data
        group = ['https://example.com/high', 'https://example.com/low']
        groups = [group, ['https://example.com/other']]
        media = {'author': '100001', 'images': groups, 'videos': [{'url':'https://example.com/clip.mp4'}]}
        rows = [['2024年01月01日 10:00', '甲：内容', ','.join(g[0] for g in groups), [], 0, '', [], media]]
        with tempfile.TemporaryDirectory() as tmp, patch.object(Config, 'result_path', tmp), patch.object(Config, 'fetch_path', tmp):
            service = QzoneService()
            def response(url, **kwargs):
                return Response(gif if url == group[0] else valid.getvalue())
            with patch.object(service.session, 'get', side_effect=response):
                base, _ = service.save_results({'uin':'100001'}, rows, [], '甲')
            base = Path(base)
            photos = list((base / 'pic').glob('*.png'))
            self.assertEqual(len(photos), 2)
            exported = pd.read_excel(next(base.glob('*_全部列表.xlsx')))
            self.assertEqual(json.loads(exported.iloc[0]['媒体信息'])['author'], '100001')
            html = next(base.glob('*.html')).read_text(encoding='utf-8')
            self.assertIn('<video controls', html)
            for photo in photos:
                self.assertIn('pic/' + photo.name, html)

