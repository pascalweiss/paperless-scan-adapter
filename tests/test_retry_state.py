"""Validation retry state across restarts."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'src'))

import scan_adapter  # noqa: E402


class RetryStateTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.share = Path(directory.name)
        self.state_path = self.share / 'state.json'
        self.pdf = self.share / 'watched' / 'scan.pdf'
        self.pdf.parent.mkdir()
        self.pdf.write_bytes(b'%PDF-1.4 truncated')

        self.archive = self.pdf.parent / 'archive'
        self.processed = self.pdf.parent / 'processed'
        self.failed = self.pdf.parent / 'failed'

        patcher = mock.patch.multiple(
            scan_adapter,
            RETRY_STATE_PATH=self.state_path,
            SCAN_FOLDER_PATH=self.pdf.parent,
            ARCHIVE_FOLDER_PATH=self.archive,
            PROCESSED_FOLDER_PATH=self.processed,
            FAILED_FOLDER_PATH=self.failed,
            health=scan_adapter.HealthState(),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.restart()
        self.addCleanup(self.restart)

    def restart(self):
        """Forget everything a new process would not know."""
        scan_adapter.retry_state.clear()
        scan_adapter.uploaded_files.clear()
        scan_adapter.persisted_retry_state = None
        scan_adapter.cached_token = None

    def fail_validation(self, times):
        for _ in range(times):
            scan_adapter.process_pdf_file(self.pdf, self.pdf.stat())
            scan_adapter.retry_state[str(self.pdf)]['next_retry_time'] = 0
        scan_adapter.save_retry_state()


class RetryStateTest(RetryStateTestCase):
    def test_restart_continues_the_attempt_count(self):
        self.fail_validation(3)
        self.restart()

        scan_adapter.load_retry_state()
        scan_adapter.forget_retry_state_if_changed(str(self.pdf), self.pdf.stat())
        with self.assertLogs(scan_adapter.logger, 'INFO') as logs:
            scan_adapter.process_pdf_file(self.pdf, self.pdf.stat())

        self.assertIn('Attempting validation retry 4/', logs.output[0])
        self.assertEqual(scan_adapter.retry_state[str(self.pdf)]['retry_count'], 4)

    def test_replaced_file_starts_over_and_is_kept(self):
        self.fail_validation(scan_adapter.VALIDATION_RETRY_COUNT)
        self.restart()
        self.pdf.write_bytes(b'%PDF-1.4 another truncated scan')

        scan_adapter.load_retry_state()
        scan_adapter.forget_retry_state_if_changed(str(self.pdf), self.pdf.stat())
        scan_adapter.process_pdf_file(self.pdf, self.pdf.stat())

        self.assertTrue(self.pdf.exists())
        self.assertEqual(scan_adapter.retry_state[str(self.pdf)]['retry_count'], 1)

    def test_same_size_with_other_mtime_counts_as_replaced(self):
        self.fail_validation(2)
        os.utime(self.pdf, (1, 1))
        scan_adapter.forget_retry_state_if_changed(str(self.pdf), self.pdf.stat())
        self.assertEqual(scan_adapter.retry_state, {})

    def test_missing_state_file_starts_empty(self):
        scan_adapter.load_retry_state()
        self.assertEqual(scan_adapter.retry_state, {})

    def test_unusable_state_file_starts_empty(self):
        for content in ('', '{"a": ', '[]', '{"a": 1}', '{"a": {"retry_count": 1}}', '{"a": null}'):
            with self.subTest(content=content):
                self.state_path.write_text(content)
                with self.assertLogs(scan_adapter.logger, 'WARNING'):
                    scan_adapter.load_retry_state()
                self.assertEqual(scan_adapter.retry_state, {})

    def test_save_leaves_no_temporary_file_and_writes_only_changes(self):
        self.fail_validation(1)
        self.assertEqual(sorted(p.name for p in self.share.iterdir()), ['state.json', 'watched'])
        self.assertEqual(json.loads(self.state_path.read_text()), scan_adapter.retry_state)

        self.state_path.unlink()
        scan_adapter.save_retry_state()
        self.assertFalse(self.state_path.exists())

    def test_failed_write_is_logged_and_retried(self):
        with mock.patch.object(scan_adapter.os, 'replace', side_effect=OSError('share gone')):
            with self.assertLogs(scan_adapter.logger, 'WARNING'):
                self.fail_validation(1)
        scan_adapter.save_retry_state()
        self.assertTrue(self.state_path.exists())

    def test_exhausted_count_still_uploads_a_file_that_is_valid(self):
        self.fail_validation(scan_adapter.VALIDATION_RETRY_COUNT)
        self.pdf.write_bytes(b'%PDF-1.4\n%%EOF\n')
        with mock.patch.object(scan_adapter, 'upload_to_paperless_with_retry', return_value=True) as upload:
            scan_adapter.process_pdf_file(self.pdf, self.pdf.stat())
        upload.assert_called_once_with(self.pdf)

    def test_exhausted_count_gives_up_on_a_file_that_is_still_invalid(self):
        self.fail_validation(scan_adapter.VALIDATION_RETRY_COUNT)
        self.assertTrue(scan_adapter.process_pdf_file(self.pdf, self.pdf.stat()))
        self.assertFalse(self.pdf.exists())

    def test_unreadable_file_uses_up_no_attempt_and_is_kept(self):
        self.fail_validation(scan_adapter.VALIDATION_RETRY_COUNT)
        before = dict(scan_adapter.retry_state[str(self.pdf)])
        with mock.patch('builtins.open', side_effect=OSError('share gone')):
            with self.assertRaises(OSError):
                scan_adapter.process_pdf_file(self.pdf, self.pdf.stat())
        self.assertTrue(self.pdf.exists())
        self.assertEqual(scan_adapter.retry_state[str(self.pdf)], before)


class MainLoopTestCase(RetryStateTestCase):
    """main() itself, stopped after a number of polls."""

    def run_main(self, polls):
        sleeps = iter([None] * (polls - 1) + [KeyboardInterrupt()])

        def sleep(_seconds):
            step = next(sleeps)
            if step:
                raise step

        with mock.patch.multiple(
            scan_adapter,
            PAPERLESS_ADMIN_PASSWORD='dummy',
            MIN_FILE_AGE_SECONDS=0,
            start_health_server=mock.DEFAULT,
            authenticate_paperless=mock.DEFAULT,
            sleep_with_heartbeat=sleep,
        ), mock.patch.object(scan_adapter, 'file_observations', {}):
            with self.assertLogs(scan_adapter.logger, 'INFO') as logs:
                scan_adapter.main()
        return '\n'.join(logs.output)


class MainLoopTest(MainLoopTestCase):
    def test_restart_continues_the_count_and_drops_vanished_files(self):
        self.fail_validation(3)
        gone = str(self.pdf.parent / 'gone.pdf')
        scan_adapter.retry_state[gone] = dict(scan_adapter.retry_state[str(self.pdf)])
        scan_adapter.save_retry_state()
        self.restart()

        output = self.run_main(polls=2)

        self.assertIn('Loaded retry state for 2 file(s)', output)
        self.assertIn('Attempting validation retry 4/', output)
        persisted = json.loads(self.state_path.read_text())
        self.assertEqual({key: entry['retry_count'] for key, entry in persisted.items()}, {str(self.pdf): 4})

    def test_unlistable_folder_keeps_the_persisted_state(self):
        self.fail_validation(3)
        before = self.state_path.read_text()
        self.restart()

        with mock.patch.object(scan_adapter, 'get_pdf_files', side_effect=OSError('share gone')):
            output = self.run_main(polls=1)

        self.assertIn('Error scanning folder', output)
        self.assertEqual(self.state_path.read_text(), before)

    def test_missing_folder_is_an_error_not_an_empty_listing(self):
        with self.assertRaises(OSError):
            scan_adapter.get_pdf_files(self.share / 'missing')


class DefaultsTest(unittest.TestCase):
    def test_scan_interval(self):
        self.assertEqual(scan_adapter.SCAN_INTERVAL_SECONDS, 15)

    def test_state_file_is_outside_the_watched_folder(self):
        self.assertNotIn(scan_adapter.SCAN_FOLDER_PATH, scan_adapter.RETRY_STATE_PATH.parents)


if __name__ == '__main__':
    unittest.main()
