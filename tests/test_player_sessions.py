"""Playback and account races with temporary profiles and no live services."""
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import test_download_artwork_ui as fixtures
from PySide6.QtCore import QCoreApplication, QEvent, QTimer
from PySide6.QtWidgets import QPushButton

from anime_watcher.database import LibraryDatabase
from anime_watcher.phone_server import PhoneServer
from anime_watcher.qt_ui import save_list_entry, viewer
from anime_watcher.watch_progress import playback_complete


class PlayerSessionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.DownloadArtworkTests.setUpClass()

    def setUp(self):
        fixture = fixtures.DownloadArtworkTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.w = fixture.window
        self.w.tick_timer.stop()
        self.db = self.w.db
        self.sid = fixture.seed()
        self.eid = self.db.episodes(self.sid)[0]["id"]
        self.enterContext(patch.object(self.w.player, "play"))
        self.position = self.enterContext(patch.object(self.w.player, "time", return_value=0))
        self.duration = self.enterContext(patch.object(self.w.player, "duration", return_value=1_500_000))

    def another_episode(self, season=1):
        name = "Example Show"
        path = self.w.library_root / name / f"Season {season:02}" / f"{name} - S{season:02}E02 [Dub].mp4"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"fixture")
        row, _ = self.db.index_download(path, self.w.library_root)
        return row["id"]

    def back(self):
        self.w.stack.currentWidget().findChild(QPushButton, "playerBack").click()

    def test_failed_open_back_then_retry_preserves_position_and_resumes(self):
        self.db.save_progress(self.eid, 600_000, 1_500_000)
        self.duration.return_value = 0
        self.w.play_episode(self.eid)
        self.w._playback_error("Format error")
        self.back()
        self.assertEqual(self.db.episode(self.eid)["progress_ms"], 600_000)
        self.duration.return_value = 1_500_000
        with patch.object(self.w.player, "seek") as seek:
            self.w.play_episode(self.eid)
            seek.assert_called_once_with(600_000)
        self.position.return_value = 610_000
        self.w._player_tick()
        self.assertEqual(self.db.episode(self.eid)["progress_ms"], 610_000)

    def test_close_while_still_loading_keeps_resume_position(self):
        self.db.save_progress(self.eid, 600_000, 1_500_000)
        self.duration.return_value = 0
        self.w.play_episode(self.eid)
        self.w.close()
        db = LibraryDatabase(self.db.path)
        try:
            self.assertEqual(db.episode(self.eid)["progress_ms"], 600_000)
        finally:
            db.close()

    def test_deliberate_zero_restart_of_loaded_media_is_preserved(self):
        self.db.save_progress(self.eid, 600_000, 1_500_000)
        self.w.play_episode(self.eid, 0)
        self.back()
        self.assertEqual(self.db.episode(self.eid)["progress_ms"], 0)

    def test_pending_seek_does_not_follow_episode_switch_or_retry_of_same_id(self):
        second = self.another_episode()
        for target in (second, self.eid):
            with self.subTest(target=target), patch.object(QTimer, "singleShot") as timer:
                self.duration.return_value = 0
                self.w.play_episode(self.eid, 600_000)
                retry = next(call.args[-1] for call in timer.call_args_list if call.args[0] == 50)
                self.duration.return_value = 1_500_000
                self.w.play_episode(target, 0)
                with patch.object(self.w.player, "seek") as seek:
                    retry()
                    seek.assert_not_called()
                self.back()

    def test_reopened_autoplay_toggle_matches_actual_episode_transition(self):
        second = self.another_episode()
        self.w.play_episode(self.eid)
        self.w.autoplay_check.setChecked(False)
        self.w._toggle_fullscreen()
        self.back()
        self.assertFalse(self.w.isFullScreen())
        self.assertEqual(self.w.visible_series_id, self.sid)
        self.w.play_episode(self.eid)
        self.assertFalse(self.w.autoplay_check.isChecked())
        self.position.return_value = 1_499_000
        self.w._player_tick()
        self.assertEqual(self.w.current_episode_id, self.eid)
        self.w.autoplay_check.setChecked(True)
        self.w._player_tick()
        self.assertEqual(self.w.current_episode_id, second)

    def test_completion_thresholds_and_phone_progress(self):
        self.assertFalse(playback_complete(0, 60_000))
        self.assertFalse(playback_complete(80_999, 90_000))
        self.assertTrue(playback_complete(81_000, 90_000))
        self.assertFalse(playback_complete(600_000, 0))
        self.assertTrue(playback_complete(515_000, 600_000))
        self.assertTrue(playback_complete(1_350_000, 1_500_000))
        # Exercise the real SQL path without starting an HTTP listener.
        phone = PhoneServer.__new__(PhoneServer)
        phone.database = self.db.path
        phone.stream = lambda *_: {"episode": self.eid, "duration": 90}
        phone.progress("local", {"stream": "fixture", "position": 10})
        self.assertEqual(self.db.continue_watching()[0]["id"], self.eid)
        phone.progress("local", {"stream": "fixture", "position": 81})
        self.assertEqual(self.db.episode(self.eid)["completed"], 1)

    def test_short_clip_does_not_sync_after_ten_seconds(self):
        self.duration.return_value = 90_000
        self.w.play_episode(self.eid)
        with patch.object(self.w, "_sync_anilist_progress") as sync:
            self.position.return_value = 10_000
            self.w._player_tick()
            sync.assert_not_called()
            self.assertEqual(self.db.continue_watching()[0]["id"], self.eid)
            self.position.return_value = 81_000
            self.w._player_tick()
            sync.assert_called_once_with(self.eid)
            self.assertEqual(self.db.continue_watching(), [])

    def verify(self, token):
        self.w.anilist_client_id.setText("100")
        self.w.anilist_token.setText(token)
        self.w._connect_anilist()
        job = self.w._start_worker.call_args.args[0]
        self.assertIs(job.function, viewer)
        return job.signals

    def switch_profile(self):
        profile = self.w.profile_manager.create("B")
        self.w.show_settings()
        self.w.profile_combo.setCurrentIndex(self.w.profile_combo.findData(profile.id))
        self.w._switch_profile()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.w.show_settings()
        self.assertEqual(self.w.profile_manager.active.id, profile.id)

    def test_previous_profile_verification_success_and_failure_ignored(self):
        self.w.show_settings()
        old = self.verify("old")
        self.switch_profile()
        with patch("anime_watcher.qt_ui.protect_secret") as protect:
            old.failed.emit("old error")
            old.done.emit({"name": "A"})
            protect.assert_not_called()
        self.assertFalse(self.w.db.setting("anilist_token_protected"))
        self.assertFalse(self.w.db.setting("anilist_viewer_name"))
        self.assertEqual(self.w.anilist_status.text(), "Not connected")

    def test_replacement_and_disconnect_invalidate_pending_verifications(self):
        self.w.show_settings()
        with patch("anime_watcher.qt_ui.protect_secret", return_value="placeholder") as protect:
            first = self.verify("first")
            second = self.verify("second")
            second.done.emit({"name": "New"})
            first.done.emit({"name": "Old"})
            first.failed.emit("late failure")
            self.assertEqual(self.db.setting("anilist_viewer_name"), "New")
            self.assertIn("New", self.w.anilist_status.text())
            pending = self.verify("third")
            self.w._disconnect_anilist()
            pending.done.emit({"name": "Cancelled"})
            self.assertFalse(self.db.setting("anilist_token_protected"))
            protect.assert_called_once_with("second")

    def sync(self, eid):
        self.w._start_worker.reset_mock()
        with patch.object(self.w, "_anilist_token_value", return_value="dummy"):
            self.w._sync_anilist_progress(eid)
        job = self.w._start_worker.call_args.args[0]
        self.assertIs(job.function, save_list_entry)
        return job

    def test_anilist_total_comes_from_provider_and_refreshes_on_schedule(self):
        self.db.link_anilist(self.sid, {"id": 5, "status": "FINISHED", "episodes": 12})
        job = self.sync(self.eid)
        self.assertEqual(job.args[2:4], (1, "CURRENT"))
        job.signals.failed.emit("retry")
        self.db.update_release_schedule({"id": 5, "status": "FINISHED", "episodes": 1})
        job = self.sync(self.eid)
        self.assertEqual(job.args[2:4], (1, "COMPLETED"))
        job.signals.done.emit({})
        self.assertEqual(self.db.setting("anilist_synced_progress"), {str(self.sid): 1})

    def test_relink_unknown_total_and_multiple_seasons_do_not_assert_completion(self):
        self.db.link_anilist(self.sid, {"id": 4, "status": "FINISHED", "episodes": 1})
        self.db.link_anilist(self.sid, {"id": 5, "status": "FINISHED", "episodes": None})
        job = self.sync(self.eid)
        self.assertEqual(job.args[2:4], (1, "CURRENT"))
        second = self.another_episode(season=2)
        self.db.update_release_schedule({"id": 5, "status": "FINISHED", "episodes": 2})
        job = self.sync(second)
        self.assertEqual(job.args[2:4], (2, "CURRENT"))
        self.switch_profile()
        job.signals.failed.emit("wrong profile")
        self.assertEqual(self.w.db.connection.execute("SELECT count(*) FROM notifications").fetchone()[0], 0)

    def test_existing_database_adds_unknown_total_without_losing_progress(self):
        path = Path(self.db.path).with_name("legacy.db")
        legacy = sqlite3.connect(path)
        try:
            legacy.execute("CREATE TABLE series(id INTEGER PRIMARY KEY,title TEXT,anilist_id INTEGER)")
            legacy.execute("INSERT INTO series VALUES (1,'Existing',123)")
            legacy.commit()
        finally:
            legacy.close()
        migrated = LibraryDatabase(path)
        try:
            self.assertEqual(migrated.get_series(1)["anilist_id"], 123)
            self.assertIsNone(migrated.get_series(1)["anilist_episodes"])
        finally:
            migrated.close()
