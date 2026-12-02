"""Exercise packaging without QQ credentials, a live account or external networking."""
import hashlib
import io
import json
import shutil
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook
from PIL import Image

from gui.archive_media import cache_picture, visible_record
from gui.offline_archive import OfflineExportCancelled, export_offline_archive
from gui.record_merge import write_archive
from util import ConfigUtil as Config


class Resources(HTMLParser):
    def __init__(self):
        super().__init__()
        self.sources = []

    def handle_starttag(self, tag, attributes):
        self.sources.extend(v for key, v in attributes if key in ('src', 'poster'))


class Response:
    def __init__(self, status, data):
        self.status_code = status
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def iter_content(self, chunk_size):
        yield self.data


class OfflineArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.account = '100001'
        self.base = self.root / 'source'
        self.base.mkdir()
        self.destination = self.root / 'backup'
        self.cache = self.root / 'cache'
        for key, path in [('fetch_path', self.root / 'raw'), ('temp_path', self.cache)]:
            setting = patch.object(Config, key, str(path))
            setting.start()
            self.addCleanup(setting.stop)
        data = io.BytesIO()
        Image.new('RGB', (16, 16), '#335599').save(data, format='PNG')
        self.png = data.getvalue()

    def sheet(self, media, body='甲：正文', comments='', likers=''):
        book = Workbook()
        book.active.append(['时间', '内容', '图片链接', '评论', '点赞数', '来源', '点赞者', '媒体信息'])
        book.active.append(['2024年01月01日', body, '', comments, 2, '自己', likers,
                            json.dumps(media, ensure_ascii=False)])
        book.save(self.base / f'{self.account}_全部列表.xlsx')
        book.close()

    def run_export(self, **kw):
        return export_offline_archive(self.account, self.base, self.destination, **kw)

    def test_moving_bundle_without_source_or_cache(self):
        pic = self.base / 'pic'
        pic.mkdir()
        (pic / 'image.png').write_bytes(self.png)
        cover_url = 'https://example.com/cover.jpg?signature=private'
        avatars = self.cache / 'avatars'
        avatars.mkdir(parents=True)
        (avatars / '100002.jpg').write_bytes(self.png)
        clips = self.base / 'video'
        clips.mkdir()
        def box(name, payload):
            return (8 + len(payload)).to_bytes(4, 'big') + name + payload
        movie = box(b'ftyp', b'isom0000') + box(b'moov', b'abcd') + box(b'mdat', b'1234')
        (clips / 'clip.mp4').write_bytes(movie)
        self.sheet({'author': '100002', 'images': [['pic/image.png'], ['pic/image.png', cover_url]],
                    'videos': [{'local': 'video/clip.mp4', 'cover': cover_url}],
                    'repost': '<被转发的正文>', 'repost_name': '乙'},
                   '甲：<script>正文</script>\n[视频] https://example.com/clip.mp4?signature=private',
                   "[['12:00', '评论<&>', '丙', '100002']]", "['丁']")
        progress = []
        with patch('requests.Session.get', side_effect=AssertionError('unexpected network')):
            result = self.run_export(download=False, progress=lambda _, p: progress.append(p))
        self.assertEqual(result['records'], 1)
        self.assertEqual(result['saved'], 4)
        self.assertEqual(progress[-1], 100)
        self.assertEqual(progress, sorted(progress))
        moved = self.root / 'moved'
        self.destination.rename(moved)
        shutil.rmtree(self.base)
        shutil.rmtree(self.cache)
        manifest = json.loads((moved / 'manifest.json').read_text(encoding='utf-8'))
        records = (moved / 'records.json').read_text(encoding='utf-8')
        page = (moved / 'index.html').read_text(encoding='utf-8')
        self.assertNotIn('signature=', records + page)
        self.assertNotIn(str(self.base), records + page)
        self.assertIn('&lt;script&gt;正文&lt;/script&gt;', page)
        self.assertIn('评论&lt;&amp;&gt;', page)
        self.assertIn('&lt;被转发的正文&gt;', page)
        self.assertIn('丁', page)
        self.assertEqual(len(manifest['files']), 2)
        for asset in manifest['files']:
            data = (moved / asset['path']).read_bytes()
            self.assertEqual(hashlib.sha256(data).hexdigest(), asset['sha256'])
            self.assertEqual(len(data), asset['bytes'])
        resources = Resources()
        resources.feed(page)
        self.assertEqual(len(resources.sources), 5)
        for src in resources.sources:
            self.assertTrue(src.startswith('media/'))
            self.assertTrue((moved / src).is_file())

    def test_placeholder_missing_cover_only_and_unverified(self):
        pic = self.base / 'pic'
        pic.mkdir()
        (pic / 'placeholder.gif').write_bytes(b'GIF89a\x54\x01\x40\x01' + bytes(2028))
        (pic / 'cover.png').write_bytes(self.png)
        self.sheet({'images': [['pic/placeholder.gif'], ['https://example.com/none.jpg']],
                    'videos': [{'missing': True, 'cover': 'pic/cover.png'},
                               {'page': 'https://v.qq.com/x/page/clip.html?token=secret'},
                               {'missing': True}]})
        with patch('requests.Session.get', side_effect=AssertionError('unexpected network')):
            result = self.run_export(download=False)
        self.assertEqual([result[k] for k in ('saved', 'missing', 'cover_only', 'unverified')], [0, 2, 1, 2])
        page = (self.destination / 'index.html').read_text(encoding='utf-8')
        self.assertIn('仅有封面', page)
        self.assertIn('https://v.qq.com/x/page/clip.html', page)
        self.assertNotIn('token=secret', page)
        self.assertNotIn('<video ', page)

    def test_download_fallback_dedup_and_matching_status(self):
        group = ['https://example.com/a.png', 'https://example.com/b.png']
        self.sheet({'images': [group, group, ['https://example.com/expired.jpg']],
                    'videos': [{'url': 'https://example.com/expired.mp4'},
                               {'url': 'https://example.com/index.m3u8'}]})
        with patch('requests.Session.get', side_effect=[
                Response(200, b'<html>invalid</html>'), Response(200, self.png), Response(404, b''),
                Response(200, b'\x00\x00\x00\x18ftypisom')]) as get:
            result = self.run_export()
        self.assertEqual(get.call_count, 4)
        self.assertEqual([result[k] for k in ('saved', 'missing', 'cover_only', 'unverified')], [2, 2, 0, 1])

    def test_preferred_photo_before_cached_thumbnail_with_offline_fallback(self):
        group = ['https://example.com/full', 'https://example.com/small']
        self.sheet({'images': [group, group]})
        cached = cache_picture(group[1])
        cached.parent.mkdir(parents=True)
        cached.write_bytes(self.png)
        image = io.BytesIO()
        Image.new('RGB', (256, 192), '#669944').save(image, format='PNG')
        full = image.getvalue()
        for download, available, stored, variant, size, calls in [
                (True, True, False, 'preferred', (256, 192), 1),
                (True, False, False, 'fallback', (16, 16), 1),
                (False, True, False, 'fallback', (16, 16), 0),
                (True, False, True, 'preferred', (256, 192), 0)]:
            with self.subTest(download=download, available=available, stored=stored):
                self.destination = self.root / f'{download}-{available}-{stored}'
                if stored:
                    cache_picture(group[0]).write_bytes(full)
                response = Response(200, full) if available else Response(404, b'')
                with patch('requests.Session.get', return_value=response) as get:
                    self.assertEqual(self.run_export(download=download)['saved'], 2)
                self.assertEqual(get.call_count, calls)
                if calls:
                    self.assertEqual(get.call_args.args, (group[0],))
                records = json.loads((self.destination / 'records.json').read_text(encoding='utf-8'))
                asset = records[0]['images'][0]
                self.assertEqual(asset, records[0]['images'][1])
                self.assertEqual((asset['variant'], asset['width'], asset['height']), (variant, *size))
                self.assertEqual((self.destination / asset['path']).read_bytes(), self.png if variant == 'fallback' else full)
                page = (self.destination / 'index.html').read_text(encoding='utf-8')
                self.assertIn(f'{size[0]} × {size[1]} 像素', page)
                self.assertEqual('可能为缩略图' in page, variant == 'fallback')

    def test_native_json_retains_long_comment_and_takes_priority_over_excel(self):
        comment = '字' * 40000 + '评论结尾'
        row = ['日期', '甲：完整记录', '', [['时间', comment, '乙', '']], 0, '', [],
               {'images': [['https://example.com/a'], ['https://example.com/b']]}]
        write_archive(self.base, [row])
        for with_outdated_sheet in (False, True):
            with self.subTest(with_outdated_sheet=with_outdated_sheet):
                if with_outdated_sheet:
                    self.sheet({}, body='甲：旧表中的正文')
                self.destination = self.root / str(with_outdated_sheet)
                result = self.run_export(download=False)
                records = json.loads((self.destination / 'records.json').read_text(encoding='utf-8'))
                self.assertEqual(result['unverified'], 2)
                self.assertEqual(records[0]['text'], '完整记录')
                self.assertEqual(records[0]['comments'][0]['text'], comment)
                self.assertIn(comment, (self.destination / 'index.html').read_text(encoding='utf-8'))

    def test_raw_snapshot_photo_candidates_with_reordered_legacy_columns(self):
        old = {'created_time': 100, 'name': '甲', 'content': '旧图', 'pic': [
            {'url': 'https://example.com/original', 'url1': 'https://example.com/small'}]}
        key, _ = visible_record(old)
        raw = Path(Config.fetch_path) / self.account
        raw.mkdir(parents=True)
        (raw / 'qzone_moments_all.json').write_text(json.dumps({'msglist': [old]}), encoding='utf-8')
        photo = cache_picture(old['pic'][0]['url'])
        photo.parent.mkdir(parents=True)
        photo.write_bytes(self.png)
        book = Workbook()
        book.active.append(['内容', '图片链接', '时间', '评论'])
        book.active.append([key[1], old['pic'][0]['url1'], key[0], '[]'])
        book.save(self.base / f'{self.account}_全部列表.xlsx')
        book.close()
        result = self.run_export(download=False)
        self.assertEqual(result['saved'], 1)
        records = json.loads((self.destination / 'records.json').read_text(encoding='utf-8'))
        self.assertEqual(records[0]['text'], old['content'])
        self.assertEqual(len(records[0]['images']), 1)

    def test_cancel_rolls_back_and_existing_directories_are_preserved(self):
        self.sheet({'images': [['https://example.com/a.png']]})
        stop = []
        with self.assertRaises(OfflineExportCancelled):
            self.run_export(download=False, cancelled=lambda: bool(stop),
                            progress=lambda msg, p: stop.append(True) if '整理' in msg else None)
        self.assertFalse(self.destination.exists())
        self.assertFalse(list(self.root.glob('.qzone-export-*')))
        self.destination.mkdir()
        original = self.destination / 'keep'
        original.write_text('original', encoding='utf-8')
        with self.assertRaises(FileExistsError):
            self.run_export(download=False)
        self.assertEqual(original.read_text(encoding='utf-8'), 'original')


if __name__ == '__main__':
    unittest.main()
