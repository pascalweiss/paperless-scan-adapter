"""Where a scan goes once it is handled, and how long it stays there."""

import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_retry_state import MainLoopTestCase, RetryStateTestCase, scan_adapter  # noqa: E402

VALID_PDF = b'%PDF-1.4\n%%EOF\n'
DAY = 86400


def age(path, days):
    then = time.time() - days * DAY
    os.utime(path, (then, then))


class ScanFoldersTest(RetryStateTestCase):
    def process(self, upload_succeeds=True):
        with mock.patch.object(
            scan_adapter, 'upload_to_paperless_with_retry', return_value=upload_succeeds
        ) as upload:
            self.handled = scan_adapter.process_pdf_file(self.pdf, self.pdf.stat())
        return upload

    def metric(self, name):
        for line in scan_adapter.render_metrics(scan_adapter.health.snapshot()).splitlines():
            if line.startswith(f'paperless_scan_adapter_{name} '):
                return int(line.split()[1])
        self.fail(f'{name} is not exported')

    def test_uploaded_scan_is_retained_and_its_period_starts_with_the_upload(self):
        self.pdf.write_bytes(VALID_PDF)
        age(self.pdf, 30)
        self.process()

        self.assertTrue(self.handled)
        self.assertFalse(self.pdf.exists())
        scan_adapter.prune_processed_files()
        self.assertEqual((self.processed / 'scan.pdf').read_bytes(), VALID_PDF)

    def test_a_taken_name_replaces_nothing(self):
        self.processed.mkdir()
        (self.processed / 'scan.pdf').write_bytes(b'earlier scan')
        self.pdf.write_bytes(VALID_PDF)
        self.process()

        self.assertEqual((self.processed / 'scan.pdf').read_bytes(), b'earlier scan')
        self.assertEqual(len(list(self.processed.iterdir())), 2)

    def test_a_taken_timestamped_name_replaces_nothing_either(self):
        with mock.patch.object(scan_adapter.time, 'strftime', return_value='20261223_120000'):
            for _ in range(4):
                self.pdf.write_bytes(VALID_PDF)
                self.process()
        self.assertEqual(len(list(self.processed.iterdir())), 4)

    def test_failed_upload_goes_to_the_archive(self):
        self.pdf.write_bytes(VALID_PDF)
        self.process(upload_succeeds=False)

        self.assertTrue((self.archive / 'scan.pdf').exists())
        self.assertFalse(self.processed.exists())
        self.assertEqual(self.metric('upload_failures_total'), 1)

    def test_failed_validation_goes_to_the_failed_folder_and_is_counted(self):
        content = self.pdf.read_bytes()
        self.assertEqual(self.metric('validation_failures_total'), 0)
        self.fail_validation(scan_adapter.VALIDATION_RETRY_COUNT)
        self.process().assert_not_called()

        self.assertEqual((self.failed / 'scan.pdf').read_bytes(), content)
        self.assertEqual(self.metric('validation_failures_total'), 1)
        self.assertEqual(scan_adapter.retry_state, {})

    def test_failed_validation_is_counted_once_when_the_move_has_to_be_repeated(self):
        self.fail_validation(scan_adapter.VALIDATION_RETRY_COUNT)
        with mock.patch.object(Path, 'rename', side_effect=OSError('share gone')):
            self.process()
            self.process()
        self.assertTrue(self.pdf.exists())
        self.process()

        self.assertTrue((self.failed / 'scan.pdf').exists())
        self.assertEqual(self.metric('validation_failures_total'), 1)

    def test_failed_move_after_an_upload_is_repeated_without_a_second_upload(self):
        self.pdf.write_bytes(VALID_PDF)
        with mock.patch.object(Path, 'rename', side_effect=OSError('share gone')):
            self.process().assert_called_once()
        self.assertFalse(self.handled)

        self.process().assert_not_called()
        self.assertTrue((self.processed / 'scan.pdf').exists())
        self.assertEqual(scan_adapter.uploaded_files, {})
        self.assertEqual(self.metric('uploads_total'), 1)

    def test_a_scan_replaced_during_its_upload_stays_a_new_scan(self):
        self.pdf.write_bytes(VALID_PDF)
        replacement = b'%PDF-1.4 another scan\n%%EOF\n'

        def upload(path):
            path.write_bytes(replacement)
            return True

        with mock.patch.object(scan_adapter, 'upload_to_paperless_with_retry', side_effect=upload):
            self.assertFalse(scan_adapter.process_pdf_file(self.pdf, self.pdf.stat()))
        self.assertEqual(self.pdf.read_bytes(), replacement)
        self.assertFalse(self.processed.exists())
        self.process().assert_called_once()

    def test_a_scan_whose_age_cannot_be_reset_is_not_moved_yet(self):
        self.pdf.write_bytes(VALID_PDF)
        with mock.patch.object(scan_adapter.os, 'utime', side_effect=OSError('share gone')):
            self.process()
        self.assertTrue(self.pdf.exists())

        self.process().assert_not_called()
        self.assertTrue((self.processed / 'scan.pdf').exists())

    def test_failed_move_to_the_archive_keeps_the_scan(self):
        self.pdf.write_bytes(VALID_PDF)
        with mock.patch.object(Path, 'rename', side_effect=OSError('share gone')):
            self.process(upload_succeeds=False)
        self.assertFalse(self.handled)
        self.assertTrue(self.pdf.exists())

    def test_a_new_scan_under_the_name_of_an_unmoved_one_is_uploaded(self):
        self.pdf.write_bytes(VALID_PDF)
        with mock.patch.object(Path, 'rename', side_effect=OSError('share gone')):
            self.process()
        self.pdf.write_bytes(b'%PDF-1.4 another scan\n%%EOF\n')
        self.process().assert_called_once()

    def test_prune_deletes_only_expired_pdfs_in_the_processed_folder(self):
        for folder in (self.processed, self.archive, self.failed):
            folder.mkdir()
            for name, days in (('old.pdf', 15), ('recent.pdf', 13), ('old.txt', 15)):
                (folder / name).write_bytes(VALID_PDF)
                age(folder / name, days)
        age(self.pdf, 15)

        scan_adapter.prune_processed_files()

        def names(folder):
            return sorted(path.name for path in folder.iterdir())
        self.assertEqual(names(self.processed), ['old.txt', 'recent.pdf'])
        for folder in (self.archive, self.failed):
            self.assertEqual(names(folder), ['old.pdf', 'old.txt', 'recent.pdf'])
        self.assertTrue(self.pdf.exists())

    def test_prune_follows_the_configured_period(self):
        self.processed.mkdir()
        scan = self.processed / 'scan.pdf'
        scan.write_bytes(VALID_PDF)
        age(scan, 15)
        with mock.patch.object(scan_adapter, 'PROCESSED_RETENTION_DAYS', 20):
            scan_adapter.prune_processed_files()
        self.assertTrue(scan.exists())

    def test_prune_without_a_processed_folder_does_nothing(self):
        scan_adapter.prune_processed_files()
        self.assertFalse(self.processed.exists())

    def test_subfolders_are_no_input(self):
        for folder in (self.processed, self.archive, self.failed):
            folder.mkdir()
            (folder / 'handled.pdf').write_bytes(VALID_PDF)
        self.assertEqual(scan_adapter.get_pdf_files(self.pdf.parent), [self.pdf])


class ConfigurationTest(RetryStateTestCase):
    def test_distinct_folders_are_accepted(self):
        self.assertEqual(scan_adapter.configuration_errors(), [])

    def test_shared_folders_and_a_period_below_a_day_are_errors(self):
        for name, value in (
            ('PROCESSED_FOLDER_PATH', self.pdf.parent),
            ('PROCESSED_FOLDER_PATH', self.archive),
            ('FAILED_FOLDER_PATH', self.processed),
            ('PROCESSED_RETENTION_DAYS', 0),
            ('PROCESSED_RETENTION_DAYS', -1),
        ):
            with self.subTest(name=name, value=value), mock.patch.object(scan_adapter, name, value):
                self.assertEqual(len(scan_adapter.configuration_errors()), 1)


class MainLoopFoldersTest(MainLoopTestCase):
    def test_an_uploaded_scan_is_uploaded_once_and_expired_ones_are_pruned(self):
        self.pdf.write_bytes(VALID_PDF)
        self.processed.mkdir()
        expired = self.processed / 'expired.pdf'
        expired.write_bytes(VALID_PDF)
        age(expired, 15)

        with mock.patch.object(
            scan_adapter, 'upload_to_paperless_with_retry', return_value=True
        ) as upload:
            self.run_main(polls=4)

        upload.assert_called_once_with(self.pdf)
        self.assertEqual([path.name for path in self.processed.iterdir()], ['scan.pdf'])

    def test_a_failed_move_is_repeated_by_the_loop_without_a_second_upload(self):
        self.pdf.write_bytes(VALID_PDF)
        rename = Path.rename
        failures = [OSError('share gone')]

        def fail_once(path, target):
            if failures:
                raise failures.pop()
            return rename(path, target)

        with mock.patch.object(
            scan_adapter, 'upload_to_paperless_with_retry', return_value=True
        ) as upload, mock.patch.object(Path, 'rename', fail_once):
            self.run_main(polls=6)

        upload.assert_called_once_with(self.pdf)
        self.assertEqual([path.name for path in self.processed.iterdir()], ['scan.pdf'])

    def test_a_configuration_error_exits(self):
        with mock.patch.object(scan_adapter, 'PROCESSED_RETENTION_DAYS', 0):
            with self.assertRaises(SystemExit):
                self.run_main(polls=1)


if __name__ == '__main__':
    unittest.main()
