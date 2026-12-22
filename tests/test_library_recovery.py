"""Folder switching, rename recovery and portable shutdown using disposable libraries."""
import os
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtWidgets import QDialog, QLineEdit, QMessageBox, QPushButton, QSpinBox

from anime_watcher.database import LibraryDatabase
from anime_watcher.library_actions import update_episode_version
from anime_watcher.library_tools import backup_directory, inspect_backup
from anime_watcher.portable_library import load_portable
from tests import test_download_artwork_ui as fixtures


class LibraryRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.DownloadArtworkTests.setUpClass()

    def setUp(self):
        self.fixture = fixtures.DownloadArtworkTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.window = win = self.fixture.window
        win._experience_timer.stop()
        self.db, self.root = win.db, win.library_root
        self.sid = self.fixture.seed()
        self.eid = self.db.episodes(self.sid)[0]['id']
        self.db.set_series_preferences(self.sid, favorite=True)
        self.db.save_progress(self.eid, 340000, 1500000)
        self.initial = dict(self.db.episode(self.eid))
        self.other = self.root.with_name('other')
        self.other.mkdir()
        win.show_settings()
        self.addCleanup(win.profile_manager.attach_portable, None)
        self.addCleanup(setattr, win, '_portable_worker', None)

    def select_folder(self, path, accept=True):
        self.window.library_entry.setText(str(path))
        with patch.object(QMessageBox, 'question', return_value=(
                QMessageBox.StandardButton.Yes if accept else QMessageBox.StandardButton.No)) as confirm, \
             patch.object(QMessageBox, 'information') as info, patch.object(QMessageBox, 'warning') as warning, \
             patch.object(QMessageBox, 'critical') as error:
            self.window.findChild(QPushButton, 'saveLibraryFolder').click()
        return confirm, info, warning, error

    def assert_original(self):
        self.assertEqual(self.window.library_root, self.root)
        self.assertEqual(self.db.setting('library_root'), str(self.root))
        self.assertEqual(dict(self.db.episode(self.eid)), self.initial)
        self.assertTrue(self.db.get_series(self.sid)['favorite'])
        self.assertTrue(Path(self.initial['path']).is_file())

    def test_typo_and_cancel_leave_profile_untouched(self):
        typo = self.root.with_name('typo')
        self.select_folder(typo)[2].assert_called_once()
        self.assertFalse(typo.exists())
        self.assert_original()
        confirm = self.select_folder(self.other, accept=False)[0]
        self.assertIn('1 current', confirm.call_args.args[2])
        self.assertIn('0 videos', confirm.call_args.args[2])
        self.assert_original()

    def test_switch_restores_ids_progress_and_favorites_but_not_account_settings(self):
        self.db.set_series_language_preference(self.sid, 'Dub')
        self.db.set_setting('anilist_viewer_name', 'Before')
        self.db.set_setting(f'custom_skip_episode:{self.eid}', {'intro': [10, 100]})
        self.select_folder(self.other)[3].assert_not_called()
        self.assertEqual(self.db.all_episodes(), [])
        backups = list(backup_directory(self.window.data_root, 'default').glob('*before-switch*.sqlite'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(inspect_backup(backups[0], 'default')['videos'], 1)
        self.fixture.seed('Other series')
        self.assertEqual(self.db.setting(f'custom_skip_episode:{self.eid}'), None)
        self.assertEqual(self.db.series_language_preference(self.sid), 'Sub')
        self.db.set_setting('anilist_viewer_name', 'After')
        self.select_folder(self.root)[3].assert_not_called()
        self.assert_original()
        self.assertEqual(self.db.setting('anilist_viewer_name'), 'After')
        self.assertEqual(self.db.series_language_preference(self.sid), 'Dub')
        self.assertEqual(self.db.setting(f'custom_skip_episode:{self.eid}'), {'intro': [10, 100]})
        self.select_folder(self.other)[3].assert_not_called()
        self.assertEqual(self.db.series()[0]['title'], 'Other series')
        self.assertFalse(self.db.series()[0]['favorite'])

    def test_scan_failure_rolls_back_root_and_all_records(self):
        for method in ('prepare_library_scan', 'scan_library'):
            with self.subTest(method=method), patch.object(self.db, method, side_effect=OSError('drive offline')):
                self.select_folder(self.other)[3].assert_called_once()
                self.assertFalse(self.db.connection.in_transaction)
                self.assert_original()
        with patch('anime_watcher.library_tools.backup_library', side_effect=OSError('full')):
            self.select_folder(self.other)[3].assert_called_once()
        self.assert_original()

    def test_interrupted_scan_does_not_commit_partial_changes_later(self):
        file = Path(self.initial['path'])
        file.with_name('Example Show - S01E02 [Dub].mp4').write_bytes(b'test')
        self.db.connection.execute("""CREATE TRIGGER fail_scan BEFORE INSERT ON episodes
            WHEN NEW.episode = 2 BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
        self.db.connection.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.scan_library(self.root)
        self.assertFalse(self.db.connection.in_transaction)
        self.db.set_setting('unrelated', 1)
        self.assert_original()

    def test_display_title_does_not_split_variant_group(self):
        self.db.update_metadata(self.sid, 'Official Title', 'Summary', '', 50)
        second = Path(self.initial['path']).with_name('Example Show - S01E02 [Sub].mp4')
        second.write_bytes(b'fixture')
        episode, _ = self.db.index_download(second, self.root)
        self.assertEqual(update_episode_version(self.db, self.root, episode['id'], 1, 1, 'Sub'), self.sid)
        self.db.scan_library(self.root)
        self.assertEqual(len(self.db.episode_variants(self.eid)), 2)
        self.assertEqual(len(self.db.series()), 1)
        self.assertFalse((self.root / 'Official Title').exists())
        self.assertEqual(self.db.get_series(self.sid)['display_title'], 'Official Title')

    def test_failed_refresh_keeps_committed_episode_and_series_renames(self):
        def choose(dialog):
            if dialog.findChildren(QSpinBox):
                dialog.findChildren(QSpinBox)[1].setValue(2)
            else:
                dialog.findChild(QLineEdit).setText('New Name')
            return QDialog.DialogCode.Accepted

        with patch.object(QDialog, 'exec', choose), patch.object(QMessageBox, 'critical') as error:
            for rename, item, folder in ((self.window._rename_episode, self.eid, 'Example Show'),
                                         (self.window._rename_series, self.sid, 'New Name')):
                with patch.object(self.db, 'scan_library', side_effect=OSError('read fault')):
                    rename(item)
                self.assertIn('refresh failed', error.call_args.args[1])
                row = self.db.episode(self.eid)
                self.assertTrue(Path(row['path']).is_file())
                self.assertEqual(Path(row['path']).relative_to(self.root).parts[0], folder)
                self.assertEqual(row['episode'], 2)
                self.db.scan_library(self.root)
                self.assertEqual(self.db.episode(self.eid)['progress_ms'], 340000)

    def worker(self):
        return self.fixture.mocks[-2].call_args.args[0]

    def test_close_drains_later_playback_and_external_writes_before_eject(self):
        win = self.window
        win._enable_portable()
        first = self.worker()
        old = first.function(*first.args)
        self.db.save_progress(self.eid, 430000, 1500000)
        with patch('anime_watcher.experience_ui.QTimer'):
            self.assertFalse(win._experience_can_close())
            first.signals.done.emit(old)
            second = self.worker()
            self.assertIsNot(second, first)
            self.assertFalse(win._experience_can_close())
            second.signals.done.emit(second.function(*second.args))
            with sqlite3.connect(self.db.path) as other:
                other.execute('UPDATE episodes SET progress_ms=510000 WHERE id=?', (self.eid,))
            other.close()
            self.assertFalse(win._experience_can_close())
            last = self.worker()
            self.assertIsNot(last, second)
            last.signals.done.emit(last.function(*last.args))
            self.assertTrue(win._experience_can_close())
        destination = self.other / 'drive-copy.db'
        load_portable(self.root, 'default', destination, self.other / 'artwork')
        db = LibraryDatabase(destination)
        try:
            self.assertEqual(db.episode(self.eid)['progress_ms'], 510000)
        finally:
            db.close()

    def test_declined_portable_close_keeps_download_queue_usable(self):
        win = self.window
        win._enable_portable()
        with patch('anime_watcher.experience_ui.QTimer'), \
             patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No), \
             patch.object(win.download_queue, 'stop') as stop:
            self.assertFalse(win.close())
            self.worker().signals.failed.emit('Drive unavailable')
            self.assertFalse(win.close())
            stop.assert_not_called()
            self.assertFalse(win._closing)
            self.assertFalse(win._portable_closing)

    def test_failed_sync_warns_before_closing_without_portable_progress(self):
        win = self.window
        win._enable_portable()
        with patch('anime_watcher.experience_ui.QTimer'), \
             patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No) as question:
            self.assertFalse(win._experience_can_close())
            self.worker().signals.failed.emit('Drive unavailable')
            self.assertFalse(win._experience_can_close())
            question.assert_called_once()
            self.assertIn('not synced', win.portable_status.text())
            self.assertFalse(win._portable_closing)
            self.assert_original()
