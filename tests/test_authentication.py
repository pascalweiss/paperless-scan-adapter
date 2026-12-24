"""How the adapter authenticates: a static API token, or a login that is reused."""

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_retry_state import MainLoopTestCase, scan_adapter  # noqa: E402

VALID_PDF = b'%PDF-1.4\n%%EOF\n'
STATIC_TOKEN = 'static-value-for-the-test'


class FakePaperless:
    """Stands in for requests.post and requests.get and records the calls."""

    def __init__(self):
        self.accepted = set()
        self.logins = 0
        self.login_works = True
        self.login_outages = []
        self.issue_valid_tokens = True
        self.check_status = 200
        self.uploads = []
        self.upload_errors = []

    def post(self, url, headers, timeout, json=None, files=None):
        if url.endswith('/api/token/'):
            if self.login_outages:
                outage = self.login_outages.pop(0)
                if isinstance(outage, Exception):
                    raise outage
                return self.response(outage)
            if not self.login_works:
                return self.response(400)
            self.logins += 1
            token = f'issued-{self.logins}'
            if self.issue_valid_tokens:
                self.accepted = {f'Token {token}'}
            return self.response(200, {'token': token})
        self.uploads.append(headers['Authorization'])
        if headers['Authorization'] not in self.accepted:
            return self.response(401)
        if self.upload_errors:
            raise self.upload_errors.pop(0)
        return self.response(200, 'task-id')

    def get(self, url, headers, timeout):
        accepted = headers['Authorization'] in self.accepted
        return self.response(self.check_status if accepted else 401)

    @staticmethod
    def response(status, body=None):
        return mock.Mock(status_code=status, text='', json=lambda: body)


class AuthenticationTestCase(MainLoopTestCase):
    static_token = ''

    def setUp(self):
        super().setUp()
        self.paperless = FakePaperless()
        self.sleeps = []
        for patcher in (
            mock.patch.object(scan_adapter.requests, 'post', self.paperless.post),
            mock.patch.object(scan_adapter.requests, 'get', self.paperless.get),
            mock.patch.object(scan_adapter, 'PAPERLESS_API_TOKEN', self.static_token),
            mock.patch.object(scan_adapter, 'sleep_with_heartbeat', self.sleeps.append),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.pdf.write_bytes(VALID_PDF)

    def upload(self):
        return scan_adapter.upload_to_paperless_with_retry(self.pdf)


class LoginTest(AuthenticationTestCase):
    def test_one_login_serves_every_upload(self):
        self.assertTrue(scan_adapter.paperless_ready())
        self.assertTrue(self.upload())
        self.assertTrue(self.upload())
        self.assertEqual(self.paperless.logins, 1)

    def test_a_401_logs_in_again_and_repeats_the_upload_at_once(self):
        self.upload()
        self.paperless.accepted = set()
        self.assertTrue(self.upload())
        self.assertEqual(self.paperless.logins, 2)
        self.assertEqual(self.sleeps, [])

    def test_another_failure_is_retried_with_the_same_token(self):
        self.paperless.upload_errors = [ConnectionError('down')]
        self.assertTrue(self.upload())
        self.assertEqual(self.paperless.logins, 1)
        self.assertEqual(len(self.sleeps), 1)

    def test_an_outage_during_the_new_login_is_waited_out(self):
        self.upload()
        for outage in (scan_adapter.requests.ConnectionError('down'), 503):
            with self.subTest(outage=outage):
                self.sleeps.clear()
                self.paperless.accepted = set()
                self.paperless.login_outages = [outage]
                self.assertTrue(self.upload())
                self.assertEqual(len(self.sleeps), 1)

    def test_a_lasting_outage_uses_up_every_attempt(self):
        self.paperless.login_outages = [503] * scan_adapter.UPLOAD_RETRY_COUNT
        self.assertFalse(self.upload())
        self.assertEqual(len(self.sleeps), scan_adapter.UPLOAD_RETRY_COUNT - 1)

    def test_the_heartbeat_continues_between_the_requests_after_a_401(self):
        self.upload()
        self.paperless.accepted = set()
        with mock.patch.object(scan_adapter.health, 'beat') as beat:
            self.assertTrue(self.upload())
        self.assertEqual(beat.call_count, 2)

    def test_a_rejected_login_gives_up_at_once(self):
        self.paperless.login_works = False
        self.assertFalse(scan_adapter.paperless_ready())
        self.assertFalse(self.upload())
        self.assertEqual((self.paperless.uploads, self.sleeps), ([], []))

    def test_rejected_new_tokens_end_after_the_configured_attempts(self):
        self.paperless.issue_valid_tokens = False
        self.assertFalse(self.upload())
        self.assertEqual(len(self.sleeps), scan_adapter.UPLOAD_RETRY_COUNT - 1)


class StaticTokenTest(AuthenticationTestCase):
    static_token = STATIC_TOKEN

    def test_uploads_without_a_login(self):
        self.paperless.accepted = {f'Token {STATIC_TOKEN}'}
        self.assertTrue(scan_adapter.paperless_ready())
        self.assertTrue(self.upload())
        self.assertEqual(self.paperless.uploads, [f'Token {STATIC_TOKEN}'])
        self.assertEqual(self.paperless.logins, 0)

    def test_an_outage_is_waited_out(self):
        self.paperless.accepted = {f'Token {STATIC_TOKEN}'}
        self.paperless.upload_errors = [scan_adapter.requests.ConnectionError('down')]
        self.assertTrue(self.upload())
        self.assertEqual(len(self.sleeps), 1)

    def test_startup_check(self):
        self.paperless.accepted = {f'Token {STATIC_TOKEN}'}
        for status, ready in ((200, True), (403, True), (502, False)):
            with self.subTest(status=status):
                self.paperless.check_status = status
                self.assertEqual(scan_adapter.paperless_ready(), ready)

    def test_unreachable_paperless_is_not_ready(self):
        error = scan_adapter.requests.ConnectionError('down')
        with mock.patch.object(scan_adapter.requests, 'get', side_effect=error):
            self.assertFalse(scan_adapter.paperless_ready())

    def test_a_rejected_token_is_logged_without_its_value_and_archives_the_scan(self):
        with self.assertLogs(scan_adapter.logger, 'DEBUG') as logs:
            self.assertFalse(scan_adapter.paperless_ready())
            scan_adapter.process_pdf_file(self.pdf, self.pdf.stat())

        rejections = [r for r in logs.records if 'PAPERLESS_API_TOKEN was rejected' in r.getMessage()]
        self.assertEqual([r.levelname for r in rejections], ['ERROR', 'ERROR'])
        self.assertNotIn(STATIC_TOKEN, '\n'.join(logs.output))
        self.assertEqual((self.archive / 'scan.pdf').read_bytes(), VALID_PDF)
        self.assertEqual((self.paperless.logins, self.sleeps), (0, []))
        self.assertEqual(len(self.paperless.uploads), 1)

    def test_a_malformed_token_is_a_configuration_error_without_its_value(self):
        for token in ('two\nlines', 'two words', 'caf\u00e9'):
            with self.subTest(token=token), mock.patch.object(scan_adapter, 'PAPERLESS_API_TOKEN', token):
                errors = scan_adapter.configuration_errors()
                self.assertEqual(len(errors), 1)
                self.assertNotIn(token, errors[0])


class StartupTest(AuthenticationTestCase):
    def start(self, token, password):
        with mock.patch.multiple(
            scan_adapter,
            PAPERLESS_API_TOKEN=token,
            PAPERLESS_ADMIN_PASSWORD=password,
            start_health_server=mock.DEFAULT,
            wait_until=mock.Mock(side_effect=InterruptedError),
        ):
            scan_adapter.main()

    def test_either_credential_is_enough(self):
        for token, password in ((STATIC_TOKEN, ''), ('', 'dummy')):
            with self.subTest(token=bool(token)), self.assertRaises(InterruptedError):
                self.start(token, password)

    def test_no_credential_exits(self):
        with self.assertRaises(SystemExit):
            self.start('', '')


if __name__ == '__main__':
    unittest.main()
