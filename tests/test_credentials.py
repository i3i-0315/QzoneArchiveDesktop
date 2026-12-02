import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from util import credentials


class CredentialsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.account = '123456'
        self.cookies = {'uin': 'o00123456', 'p_skey': 'test-only-测试'}

    def test_migrate_all_legacy_names_and_round_trip(self):
        for name in [self.account, 'o00123456']:
            (self.folder / name).write_text(repr(self.cookies), encoding='utf-8')
        self.assertEqual(credentials.saved_accounts(self.folder), [self.account])
        for name in [self.account, 'o00123456']:
            content = (self.folder / name).read_text(encoding='utf-8')
            if os.name == 'nt':
                self.assertNotIn('test-only', content)
                self.assertEqual(json.loads(content)['storage'], 'windows-dpapi')
        self.assertEqual(credentials.load_cookie(self.folder, 'o00123456'), self.cookies)
        changed = dict(self.cookies, p_skey='renewed')
        credentials.save_cookie(self.folder, changed)
        self.assertEqual(credentials.load_cookie(self.folder, self.account), changed)

    def test_invalid_legacy_file_and_wrong_account_remain_untouched(self):
        path = self.folder / self.account
        mark = self.folder / 'should-not-exist'
        for content in [f"open({str(mark)!r}, 'w')", "{'uin': '999999'}", '{}']:
            path.write_text(content, encoding='utf-8')
            with self.assertRaises(ValueError):
                credentials.load_cookie(self.folder, self.account)
            self.assertEqual(path.read_text(encoding='utf-8'), content)
            self.assertFalse(mark.exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows DPAPI')
    def test_protection_failure_does_not_replace_original_or_write_plaintext(self):
        path = self.folder / self.account
        credentials.save_cookie(self.folder, self.cookies)
        original = path.read_bytes()
        with patch.object(credentials, '_dpapi', side_effect=OSError('failed')):
            with self.assertRaises(OSError):
                credentials.save_cookie(self.folder, self.cookies)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(credentials.load_cookie(self.folder, self.account), self.cookies)

    @unittest.skipUnless(os.name == 'nt', 'Windows DPAPI')
    def test_damaged_envelope_cannot_overwrite_account(self):
        path = self.folder / self.account
        envelope = '{"version": 1, "storage": "windows-dpapi", "data": "YWJj"}'
        path.write_text(envelope, encoding='utf-8')
        with self.assertRaises(OSError):
            credentials.load_cookie(self.folder, self.account)
        self.assertEqual(path.read_text(encoding='utf-8'), envelope)
