"""Build selection, failed staging and post-restart housekeeping."""
from pathlib import Path
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from anime_watcher import updater, __version__


class UpdateChannelTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.install = root / 'Anime Watcher'
        self.install.mkdir()
        (self.install / "Anime Watcher.exe").write_bytes(b'active')
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": str(root)}))
        self.enterContext(patch.object(updater.sys, "frozen", True, create=True))
        self.enterContext(patch.object(updater, "application_install_dir", return_value=self.install))
        self.enterContext(patch.object(updater, "UPDATE_CHANNEL", "stable"))

    def test_manual_build_blocks_public_update_at_every_boundary(self):
        with patch.object(updater, 'UPDATE_CHANNEL', 'manual'):
            for method, args in [(updater.fetch_latest_release, ()), (updater.stage_update, (None, self.install)),
                                 (updater.launch_staged_update, (None, '1.0.0'))]:
                with self.assertRaisesRegex(RuntimeError, 'disabled'):
                    method(*args)
            self.assertIsNone(updater.read_update_receipt())

    def test_failed_download_does_not_accumulate_partials(self):
        name = f'Anime-Watcher-v{__version__}-Windows.zip'
        asset = updater.ReleaseAsset(name, 'https://example.invalid/update', 10, 'a' * 64)
        release = updater.ReleaseInfo(__version__, 'v'+__version__, '', '', '', '', asset)
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "incomplete"):
                updater.stage_update(release, self.install, open_url=lambda *_a, **_k: io.BytesIO(b'abc'))
        self.assertFalse(list(updater.update_data_root().rglob("*.part")))

    def stage_receipt(self, stamp):
        backup = self.install.with_name('Anime Watcher.previous-1.1.31-20261222-' + stamp)
        (backup / '_internal').mkdir(parents=True)
        (backup / 'Anime Watcher.exe').write_bytes(b'previous')
        attempt = updater.update_data_root() / __version__ / (stamp + '-abcde123')
        attempt.mkdir(parents=True)
        archive = attempt / f'Anime-Watcher-v{__version__}-Windows.zip'
        archive.write_bytes(b'archive')
        receipt = dict(target=str(self.install), backup=str(backup), attempt=str(attempt), success=True,
                       version=__version__, reported=False)
        return receipt, backup, archive

    def test_only_confirmed_build_rotates_its_own_unmodified_rollback(self):
        first, previous, archive = self.stage_receipt('100000')
        stale = archive.with_name(archive.name + ".part")
        stale.write_bytes(b"interrupted")
        os.utime(stale, (1, 1))
        for change in ({"success":False}, {"version":"0.0.1"}, {"target":"another"}):
            updater.cleanup_confirmed_update(dict(first, **change))
            self.assertTrue(archive.exists())
        updater.cleanup_confirmed_update(first)
        self.assertFalse(archive.exists())
        self.assertFalse(stale.exists())
        self.assertTrue(previous.exists())
        second, newer, _ = self.stage_receipt('110000')
        updater.cleanup_confirmed_update(second)
        self.assertFalse(previous.exists())
        self.assertTrue(newer.exists())
        (newer / "_internal" / "keep.txt").write_text("manual")
        third, latest, _ = self.stage_receipt('120000')
        updater.cleanup_confirmed_update(third)
        self.assertTrue((newer / "_internal" / "keep.txt").is_file())
        self.assertTrue(latest.exists())

    def test_receipt_only_acknowledged_by_matching_installation(self):
        receipt, _, _ = self.stage_receipt('130000')
        path = updater.update_data_root() / 'last-result.json'
        for changes in (dict(version='0.1.0'), dict(target='elsewhere')):
            path.write_text(json.dumps(dict(receipt, **changes)))
            self.assertIsNone(updater.read_update_receipt())
        path.write_text(json.dumps(receipt))
        self.assertEqual(updater.read_update_receipt(), receipt)
