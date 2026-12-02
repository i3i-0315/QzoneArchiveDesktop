import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook

from gui.record_merge import (legacy_visible_ref, merge_archive, merge_channels, merge_friend_archive,
                              read_archive, write_archive)
from gui.services import QzoneService
from gui.workers import FetchWorker
from util import ConfigUtil as Config


def record(tid='', author='100001', body='甲 ：今天：晴', date='2024年10月10日 01:02:03',
           images=(), videos=(), comments=(), likes=0):
    return [date, body, '', list(comments), likes, '', [],
            {'author': author, 'tid': tid, 'images': list(images), 'videos': list(videos)}]


class MergeTests(unittest.TestCase):
    def test_complementary_post(self):
        a, b, c = ['https://example.com/' + i for i in 'abc']
        visible = record('p1', images=[[a, b]], videos=[{'page': a, 'url': ''}],
                         comments=[['10:00', '好', '乙', '100003']])
        feed = record('p1', body='摘要：截断', images=[[b, c], [a + '2']], videos=[{'page': a, 'url': c}],
                      comments=[['10:00', '好', '乙', '100003'], ['10:01', '好', '乙', '100003']], likes=5)
        feed[6] = ['乙']
        feed[7]['repost'] = '原文'
        rows = merge_channels(visible=[visible], feeds=[feed])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row[1], visible[1])
        self.assertEqual(row[7]['images'], [[a, b, c], [a + '2']])
        self.assertEqual(row[2], a + ',' + a + '2')
        self.assertEqual(row[7]['videos'][0]['url'], c)
        self.assertEqual((len(row[3]), row[4], row[6], row[7]['repost']), (2, 5, ['乙'], '原文'))
        self.assertEqual(visible[7]['images'], [[a, b]])

    def test_different_records_and_ambiguous_matches_survive(self):
        img = [['https://example.com/a']]
        r = record('p1', images=img)
        self.assertEqual(len(merge_channels(history=[r], visible=[record('p2', images=img)])), 2)
        self.assertEqual(len(merge_channels(history=[r], visible=[record('p1', author='100002', images=img)])), 2)
        self.assertEqual(len(merge_channels(history=[record(), record()], visible=[record()])), 3)
        self.assertEqual(len(merge_channels(history=[record(images=img), record(images=img)], visible=[r])), 3)
        self.assertEqual(len(merge_channels(history=[record(images=img)], visible=[r])), 1)
        self.assertEqual(len(merge_channels(history=[r], visible=[record('p2', date='另一时间')])), 2)

    def test_legacy_replay_and_archive_changes(self):
        legacy = ['2024年10月10日 01:02:03', '甲 ：以前的摘要', '', '']
        with_id = record('p1', body=legacy[1])
        merged = merge_channels(history=[with_id], visible=[record('p1', body='甲 ：完整的正文', likes=2)])
        previous, stats = merge_archive([legacy], merged)
        self.assertEqual(stats, dict(added=0, updated=1, total=1))
        self.assertEqual(previous[0][1], '甲 ：完整的正文')
        anon = ['2023', '匿名', '', []]
        current = merge_channels(history=[anon, anon], visible=[record('p1', likes=7)])
        rows, diff = merge_archive(previous, current)
        self.assertEqual(diff, dict(added=2, updated=1, total=3))
        self.assertEqual(merge_archive(rows, current)[1], dict(added=0, updated=0, total=3))
        self.assertEqual(merge_archive(rows, [])[1], dict(added=0, updated=0, total=3))

    def test_legacy_headers_atomic_snapshot_and_contacts(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            book = Workbook()
            book.active.append(['内容', '图片链接', '时间'])
            book.active.append(['甲：旧记录', '', '2020'])
            book.save(root / '100001_全部列表.xlsx')
            self.assertEqual(read_archive(root, '100001')[0][:2], ['2020', '甲：旧记录'])
            rows = merge_channels(visible=[record('p1')])
            write_archive(root, rows)
            with patch('gui.record_merge.os.replace', side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    write_archive(root, [])
            self.assertEqual(read_archive(root, '100001'), rows)
            (root / 'records.json').write_text('{"version":1,"records":[["oops"]]}', encoding='utf-8')
            with self.assertRaises(ValueError):
                read_archive(root, '100001')
            book = Workbook()
            book.active.append(['昵称', 'QQ', '空间主页'])
            book.active.append(['旧友', '100001', 'link'])
            book.active.append(['朋友', '100002', 'link2'])
            path = root / '好友.xlsx'
            book.save(path)
            self.assertEqual(merge_friend_archive(path, [['新名', '100001', '']]),
                             [['新名', '100001', 'link'], ['朋友', '100002', 'link2']])

    def test_migrate_old_excel_two_source_rows_and_keep_unmatched(self):
        service = QzoneService.__new__(QzoneService)
        event = self.feed('赞', tid='', cell='p1', actor='100002', key='like', subid=217)
        with tempfile.TemporaryDirectory() as temp, patch.object(Config, 'fetch_path', temp), \
             patch.object(service, 'fetch_feeds_page', return_value=([event], '', False)):
            feeds = service.fetch_all_feeds({'uin': '100001'})
        visible = record('p1', body='昵称 ：完整原帖', date=feeds[0][0])
        visible[7]['legacy_refs'] = [legacy_visible_ref({}, visible[:2])]
        current = merge_channels(visible=[visible], feeds=feeds)
        self.assertEqual(len(current), 1)
        old = [[visible[0], visible[1], '', [], 0, '', []],
               [visible[0], '100001 ：原贴', '', [], 1, '自己', []],
               [visible[0], '第三条', '', [], 0, '', []]]
        rows, diff = merge_archive(old, current)
        self.assertEqual(diff, dict(total=2, added=0, updated=1, merged_duplicates=1))
        self.assertEqual(merge_archive(rows, current)[1], dict(total=2, added=0, updated=0))
        # Same timestamp and caption, different original photo: do not assign this TID.
        old[0][2] = 'https://example.com/another-post'
        self.assertEqual(len(merge_archive(old, current)[0]), 3)

    @staticmethod
    def feed(body, actor='100001', owner='100001', tid='p1', key='entry', subid=0,
             appid=311, stamp=1700000000, cell='cell'):
        return {'comm': {'time': stamp, 'subid': subid, 'feedskey': key},
                'userinfo': {'user': {'uin': actor, 'nickname': actor}},
                'summary': {'summary': body},
                'original': {'tid': tid, 'cell_id': {'cellid': cell},
                             'cell_comm': {'appid': appid, 'time': 1700000000},
                             'cell_userinfo': {'user': {'uin': owner, 'nickname': owner}},
                             'cell_summary': {'summary': '原贴' if subid else body}}}

    def test_feed_replay_and_interactions(self):
        prefix = '长' * 45
        page = [self.feed('原贴'), self.feed('赞', actor='100002', key='like', subid=217),
                self.feed('同一评论', actor='100002', key='c1', subid=2),
                self.feed('同一评论', actor='100002', key='c2', subid=2, stamp=1700000001),
                self.feed('留言1', subid=2, appid=334, key='g1'),
                self.feed('留言2', subid=2, appid=334, key='g2'),
                self.feed('转发', actor='100004', key='fwd'),
                self.feed(prefix + '甲', tid='', key='', cell=''),
                self.feed(prefix + '乙', tid='', key='', cell='')]
        with tempfile.TemporaryDirectory() as temp, patch.object(Config, 'fetch_path', temp):
            service = QzoneService.__new__(QzoneService)
            with patch.object(service, 'fetch_feeds_page', return_value=(page, '', False)):
                rows = service.fetch_all_feeds({'uin': '100001'})
            self.assertEqual(len(rows), 6)
            main = next(r for r in rows if r[7].get('tid') == 'p1')
            self.assertEqual(len(main[3]), 2)
            self.assertEqual((main[4], main[6]), (1, ['100002']))
            self.assertEqual(len([r for r in rows if r[5] == '留言板']), 2)
            self.assertFalse(next(r for r in rows if r[7]['author'] == '100004')[7].get('tid'))
            page[0]['appinfo'] = {'likeinfo': {'like_count': 17}}
            with patch.object(service, 'fetch_feeds_page', return_value=(page, '', False)) as fetch:
                again = service.fetch_all_feeds({'uin': '100001'})
                fetch.assert_called_once_with({'uin': '100001'}, '1', None)
            self.assertEqual(len(again), 6)
            self.assertEqual(service.sync_report['feeds']['updated'], 1)
            self.assertTrue(service.sync_report['feeds']['complete'])
            self.assertEqual(next(r[4] for r in again if r[7].get('tid') == 'p1'), 17)
            with patch.object(service, 'fetch_feeds_page', return_value=([self.feed('新', tid='q', cell='q', key='q')], '', True)):
                partial = service.fetch_all_feeds({'uin': '100001'})
            self.assertEqual(len(partial), 7)
            self.assertFalse(service.sync_report['feeds']['complete'])

    def test_worker_channel_failure_and_partial_export(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(Config, 'result_path', temp), patch.object(Config, 'feeds_channel', True):
            service = QzoneService.__new__(QzoneService)
            cookies = {'uin': '100001'}
            with patch.object(service, 'get_user_info', return_value={'100001': {'nickname': '甲'}}), \
                 patch.object(service, 'fetch_history_messages', side_effect=RuntimeError('private')), \
                 patch.object(service, 'get_visible_moments', side_effect=ValueError('private')), \
                 patch.object(service, 'fetch_all_feeds', return_value=[record('p1')]) as feed, \
                 patch.object(service, 'save_results', return_value=(temp, {})):
                result, failed = [], []
                worker = FetchWorker(service, cookies, '甲')
                worker.finished_ok.connect(lambda _, path, stats: result.append(stats))
                worker.failed.connect(failed.append)
                worker.run()
                self.assertEqual(failed, [])
                self.assertEqual(result[0]['archive_changes']['added'], 1)
                self.assertFalse(result[0]['sync_report']['moments']['complete'])
                self.assertNotIn('private', json.dumps(result))
                feed.assert_called_once()
                worker.run()
                self.assertEqual(result[-1]['archive_changes'], dict(added=0, updated=0, total=1))
