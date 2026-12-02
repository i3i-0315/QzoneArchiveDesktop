"""使用完全本地的 QQ 分页响应验证历史与可见说说的增量同步。"""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from gui.page_sync import AccessStopped, read_archive, write_json
from gui.services import QzoneService
import util.ConfigUtil as Config


def moment(index):
    return {'tid': str(index), 'uin': '42', 'created_time': 120 + index,
            'name': '甲', 'content': '相同正文'}


def history(items):
    fragments = []
    for when, body in items:
        html = (f'<li class="f-single"><div class="info-detail">{when}</div>'
                f'<p class="txt-box-title ellipsis-one">{body}</p></li>')
        fragments.append("{html:'" + html + "',opuin:42}")
    raw = '_Callback({code:0,data:[' + ','.join(fragments) + ']})'
    return SimpleNamespace(content=raw.encode(), status_code=200)


class PageSyncTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for key, value in [('fetch_path', temp.name), ('fetch_channel_interval_ms', 0)]:
            config = patch.object(Config, key, value)
            config.start()
            self.addCleanup(config.stop)
        self.workdir = Path(temp.name) / '42'
        self.cookies = {'uin': 'o42'}
        self.service = QzoneService.__new__(QzoneService)
        self.visible = [moment(i) for i in range(90)]
        self.calls = []
        self.failed = {}
        self.service._get_user_qzone_info = self.visible_page

    def visible_page(self, cookies, size, offset=0):
        self.calls.append((size, offset))
        failure = self.failed.get((size, offset))
        if failure:
            raise failure
        return json.dumps({'total': len(self.visible), 'msglist': self.visible[offset:offset+size]})

    def fetch_moments(self):
        self.calls.clear()
        return self.service.get_visible_moments(self.cookies)

    def test_failed_middle_page_is_retried_after_restart(self):
        self.failed[(30, 30)] = TimeoutError()
        self.assertEqual(len(self.fetch_moments()), 60)
        archive = read_archive(self.workdir / 'qzone_moments_all.json')
        self.assertFalse(archive['meta']['completed'])
        self.assertEqual(archive['meta']['pending'], [30])
        self.service = QzoneService.__new__(QzoneService)
        self.service._get_user_qzone_info = self.visible_page
        self.failed.clear()
        self.assertEqual(len(self.fetch_moments()), 90)
        self.assertEqual(self.calls, [(1, 0), (30, 0), (30, 30)])
        self.assertTrue(self.service.sync_report['moments']['complete'])
        self.assertEqual(self.service.sync_report['moments']['added'], 30)
        self.assertEqual(read_archive(self.workdir / 'get_moments_checkpoint.json')['pending'], [])

    def test_incremental_shift_updates_comments_and_keeps_removed_posts(self):
        self.visible[0]['commentlist'] = [dict(tid='c1', name='甲', content='早')]
        self.fetch_moments()
        self.visible[0]['commentlist'] = [dict(tid='c2', name='乙', content='晚')]
        self.visible.insert(0, moment(100))
        rows = self.fetch_moments()
        self.assertEqual(self.calls, [(1, 0), (30, 0), (30, 30)])
        self.assertEqual(len(rows), 91)
        updated = next(row for row in rows if row[7]['tid'] == '0')
        self.assertEqual([comment[1] for comment in updated[3]], ['早', '晚'])
        self.assertEqual(self.service.sync_report['moments']['updated'], 1)
        self.visible.clear()
        self.assertEqual(len(self.fetch_moments()), 91)
        self.assertTrue(self.service.sync_report['moments']['complete'])

    def test_shifted_incomplete_offsets_and_legacy_complete_cache(self):
        orphan = moment(999)
        write_json(self.workdir / 'qzone_moments_all.json', {'msglist': [orphan] + self.visible[:30]})
        write_json(self.workdir / 'get_moments_checkpoint.json', {'completed': True})
        self.failed[(30, 30)] = TimeoutError()
        self.fetch_moments()
        self.failed.clear()
        self.visible.insert(0, moment(100))
        self.assertEqual(len(self.fetch_moments()), 92)
        self.assertIn((30, 60), self.calls)
        self.assertIn((30, 90), self.calls)
        self.assertTrue(self.service.sync_report['moments']['complete'])

    def test_count_failure_and_denial_keep_archive(self):
        self.failed[(30, 30)] = AccessStopped('拒绝')
        self.assertEqual(len(self.fetch_moments()), 30)
        self.assertNotIn((30, 60), self.calls)
        self.assertEqual(self.service.sync_report['moments']['pending_pages'], 2)
        self.failed[(1, 0)] = TimeoutError()
        self.assertEqual(len(self.fetch_moments()), 30)
        self.assertEqual(self.calls, [(1, 0)])
        self.assertIsNone(self.service.sync_report['moments']['total'])
        self.assertFalse(self.service.sync_report['moments']['complete'])
        self.assertFalse(read_archive(self.workdir / 'qzone_moments_all.json')['meta']['total_known'])

    def test_history_preserves_repeats_and_repairs_malformed_response(self):
        events = [(str(i), '正文') for i in range(25)]
        events[1] = events[0]
        failed = {10}
        offsets = []

        def get(cookies, offset, limit):
            if limit == 10:
                offsets.append(offset)
                if offset in failed:
                    return SimpleNamespace(content=b'<html>login</html>', status_code=200)
            return history(events[offset:offset+limit])

        self.service.get_message = get
        rows, _, total = self.service.fetch_history_messages(self.cookies)
        self.assertEqual((total, len(rows)), (25, 15))
        self.assertEqual(self.service.sync_report['history']['pending_pages'], 1)
        self.assertEqual(read_archive(self.workdir / 'get_message_all.json')['meta']['pending'], [10])
        failed.clear()
        offsets.clear()
        rows, _, total = self.service.fetch_history_messages(self.cookies)
        self.assertEqual((total, len(rows)), (25, 25))
        self.assertEqual(offsets, [0, 10])
        self.assertEqual(sum(row[0] == '0' for row in rows), 2)
        offsets.clear()
        events.insert(0, ('新增', '正文'))
        rows, _, total = self.service.fetch_history_messages(self.cookies)
        self.assertEqual((total, len(rows)), (26, 26))
        self.assertEqual(offsets, [0, 10])
        self.assertTrue(self.service.sync_report['history']['complete'])

    def test_history_empty_probe_error_and_legacy_deleted_record(self):
        write_json(self.workdir / 'get_message_all.json',
                   dict(texts=[['旧时间', '旧内容', '', '']], friends=[],
                        meta={'completed': True, 'count': 1}))
        self.service.get_message = lambda cookies, offset, limit: None
        rows, _, _ = self.service.fetch_history_messages(self.cookies)
        self.assertEqual(len(rows), 1)
        self.assertFalse(self.service.sync_report['history']['complete'])
        self.assertIsNone(self.service.sync_report['history']['total'])
        self.service.get_message = lambda cookies, offset, limit: history([])
        rows, _, total = self.service.fetch_history_messages(self.cookies)
        self.assertEqual((total, len(rows)), (0, 1))
        self.assertTrue(self.service.sync_report['history']['complete'])

    @staticmethod
    def card(attributes='', links='', title='相同正文'):
        return (f'<li class="f-single" {attributes}><div class="info-detail">同一时间</div>'
                f'<p class="txt-box-title ellipsis-one">{title}</p>{links}</li>')

    def parsed_card(self, **kwargs):
        card = self.card(**kwargs)
        message = ("_Callback({code:0,data:[{html:'" + card + "',opuin:333333}]})")
        return self.service.parse_batch_messages((0, message.encode()))[0][0]

    def test_history_identity_comes_from_unambiguous_post_evidence(self):
        post = '<a class="f-time" href="https://user.qzone.qq.com/111111/mood/abc">时间</a>'
        other = '<a href="//user.qzone.qq.com/222222/mood/other">链接</a>'
        attrs = 'data-post-tid="abc" data-author-uin="111111"'
        for card in [dict(links=post), dict(attributes=attrs), dict(attributes=attrs, links=post),
                     dict(links=post + '<blockquote>' + other + '</blockquote>')]:
            with self.subTest(card=card):
                self.assertEqual(self.parsed_card(**card)[7], {'author': '111111', 'tid': 'abc'})
        for card in [dict(links=post+other), dict(attributes=attrs, links=other),
                     dict(links='<div class="feed-comments">' + post + '</div>'),
                     dict(links=post, title='某人赞了这条说说'), dict(title=other),
                     dict(links='<div class="feed-content">' + other + '</div>'),
                     dict(attributes='data-tid="abc" data-uin="222222"')]:
            with self.subTest(card=card):
                self.assertEqual(len(self.parsed_card(**card)), 4)

    def test_history_identity_upgrade_preserves_legacy_multiplicity(self):
        legacy = ['同一时间', '相同正文', '', '']
        write_json(self.workdir / 'get_message_all.json',
                   dict(texts=[legacy, legacy], friends=[], meta={'completed': True, 'count': 2}))
        first = self.card(attributes='data-post-tid="a" data-author-uin="111111"')
        second = self.card(attributes='data-post-tid="b" data-author-uin="111111"')
        raw = ("_Callback({code:0,data:[{html:'" + first + second + "',opuin:333333}]})")
        self.service.get_message = lambda *args: SimpleNamespace(content=raw.encode(), status_code=200)
        for _ in range(2):
            rows, _, _ = self.service.fetch_history_messages(self.cookies, count=2)
            self.assertEqual([r[7]['tid'] for r in rows], ['a', 'b'])
            self.assertEqual(self.service.sync_report['history']['added'], 0)

    def test_empty_history_requires_a_recognized_success_envelope(self):
        for raw in ["_Callback({code:0,data:[]})", "_Callback({code:0,data:{msglist:[]}})",
                    "_Callback({code:0,data:{html:'',opuin:42}})"]:
            self.assertEqual(self.service._history_html(raw), [])
        for raw in ["<html>login</html>", "html:'',opuin:42", "_Callback({code:0})",
                    "_Callback({code:0,data:{unexpected:true}})"]:
            with self.assertRaises(ValueError):
                self.service._history_html(raw)
        with self.assertRaises(AccessStopped):
            self.service._history_html("_Callback({code:-3000,data:[]})")


if __name__ == '__main__':
    unittest.main()
