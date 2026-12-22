import errno
from pathlib import Path
import shutil
import tempfile
import unittest
import uuid
from unittest.mock import patch

from anime_watcher.organizer import _publish_exclusive, destination_for, move_exclusive, organize_file, parse_episode


class OrganizerTests(unittest.TestCase):
    def test_four_digit_episode_is_not_truncated_in_fallback(self):
        self.assertEqual(parse_episode("S01E1002.mp4").episode, 1002)
        self.assertEqual(parse_episode("Show Episode 9999.mp4").episode, 9999)
        self.assertEqual(parse_episode("S01E10002.mp4").episode, 0)

    def test_cross_drive_copy_verified_before_publication_and_kept_on_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, target = root/"incoming.mp4", root/"target.mp4"
            source.write_bytes(b"new video")
            def cross_drive(src, dst):
                if src == source:
                    raise OSError(errno.EXDEV, "different drives")
                _publish_exclusive(src, dst)
            with patch("anime_watcher.organizer._publish_exclusive", cross_drive):
                with patch("anime_watcher.organizer.shutil.copy2", side_effect=lambda src, dst: dst.write_bytes(b"bad video")), \
                        self.assertRaisesRegex(OSError, "did not match"):
                    move_exclusive(source, target)
                self.assertFalse(target.exists())
                self.assertEqual(source.read_bytes(), b"new video")
                target.write_bytes(b"prior version")
                with self.assertRaises(FileExistsError):
                    move_exclusive(source, target)
                self.assertEqual(target.read_bytes(), b"prior version")
                self.assertEqual(source.read_bytes(), b"new video")
                target = root/"unique.mp4"
                move_exclusive(source, target)
                self.assertEqual(target.read_bytes(), b"new video")
                self.assertFalse(source.exists())

    def test_existing_sidecars_and_subtitles_are_never_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root/"Show - 01.mp4"
            source.write_bytes(b"video")
            source.with_suffix(".en.srt").write_text("new subtitles")
            target = destination_for(source, root/"library")
            target.parent.mkdir(parents=True)
            metadata = Path(str(target) + ".source.json")
            metadata.write_text("retained metadata")
            captions = target.with_name(target.stem + " (2).en.srt")
            captions.write_text("retained subtitles")
            result = organize_file(source, root/"library")
            self.assertEqual(metadata.read_text(), "retained metadata")
            self.assertEqual(captions.read_text(), "retained subtitles")
            self.assertEqual(result.destination.with_suffix(".2.en.srt").read_text(), "new subtitles")

    def test_parses_animeheaven_season_filename(self):
        info = parse_episode("[AH2] From Old Country Bumpkin to Master Swordsman S2 - 06 (1080p)v0.mkv.mp4")
        self.assertEqual(info.title, "From Old Country Bumpkin to Master Swordsman")
        self.assertEqual(info.season, 2)
        self.assertEqual(info.episode, 6)

    def test_parses_episode_and_sub_label(self):
        info = parse_episode("Ragna Crimson - Episode 24 [English Sub].mp4")
        self.assertEqual(info.title, "Ragna Crimson")
        self.assertEqual(info.season, 1)
        self.assertEqual(info.episode, 24)
        self.assertEqual(info.language, "Sub")

    def test_parses_parenthesized_eng_dub_label(self):
        info = parse_episode("Chainsmoker Cat - S01E01 (ENG Dub).mp4")
        self.assertEqual(info.title, "Chainsmoker Cat")
        self.assertEqual(info.episode, 1)
        self.assertEqual(info.language, "Dub")

    def test_dual_audio_is_treated_as_dub(self):
        info = parse_episode("Example Show - S01E02 [Dual Audio].mkv")
        self.assertEqual(info.language, "Dub")

    def test_parses_ep_style(self):
        info = parse_episode("The World's Finest Assassin - EP12 [English Sub].mp4")
        self.assertEqual(info.title, "The World's Finest Assassin")
        self.assertEqual(info.episode, 12)

    def test_destination_structure(self):
        target = destination_for("Chainsmoker Cat - 04.mp4", r"X:\MediaLibrary")
        self.assertEqual(target.parts[-3:], ("Chainsmoker Cat", "Season 01", "Chainsmoker Cat - S01E04.mp4"))

    def test_move_does_not_overwrite_collision(self):
        tmp_path = Path(__file__).parent / ".runtime" / str(uuid.uuid4())
        try:
            source_a = tmp_path / "a" / "Show - 01.mp4"
            source_b = tmp_path / "b" / "Show - 01.mp4"
            source_a.parent.mkdir(parents=True)
            source_b.parent.mkdir(parents=True)
            source_a.write_bytes(b"first")
            source_b.write_bytes(b"second")
            library = tmp_path / "library"
            first = organize_file(source_a, library)
            second = organize_file(source_b, library)
            self.assertEqual(first.status, "moved")
            self.assertEqual(second.status, "moved")
            self.assertNotEqual(first.destination, second.destination)
            self.assertEqual(first.destination.read_bytes(), b"first")
            self.assertEqual(second.destination.read_bytes(), b"second")
        finally:
            shutil.rmtree(tmp_path, ignore_errors=True)

    def test_matching_sidecar_subtitles_move_with_episode(self):
        tmp_path = Path(__file__).parent / ".runtime" / str(uuid.uuid4())
        try:
            source = tmp_path / "downloads" / "Example Show - 01.mp4"
            subtitle = source.with_name("Example Show - 01.en.srt")
            unrelated = source.with_name("Different Show - 01.srt")
            source.parent.mkdir(parents=True)
            source.write_bytes(b"video")
            subtitle.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n", encoding="utf-8")
            unrelated.write_text("unrelated", encoding="utf-8")

            result = organize_file(source, tmp_path / "library")

            self.assertEqual(result.status, "moved")
            moved_subtitle = result.destination.with_name(result.destination.stem + ".en.srt")
            self.assertTrue(moved_subtitle.is_file())
            self.assertFalse(subtitle.exists())
            self.assertTrue(unrelated.is_file())
        finally:
            shutil.rmtree(tmp_path, ignore_errors=True)
