from __future__ import annotations

import errno
import hashlib
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".webm", ".m4v", ".mov", ".ts"}
SUBTITLE_EXTENSIONS = {".srt", ".vtt", ".ass", ".ssa"}
INVALID_WINDOWS_CHARS = re.compile(r'[<>:"/\\|?*]')


@dataclass(frozen=True)
class EpisodeInfo:
    title: str
    season: int
    episode: int
    language: str
    extension: str


@dataclass(frozen=True)
class MoveResult:
    source: Path
    destination: Path | None
    status: str
    message: str = ""


def _clean_title(value: str) -> str:
    value = re.sub(r"^\s*\[[^]]+\]\s*", "", value)
    value = re.sub(r"\.(?:mkv|mp4|avi|webm|m4v|mov|ts)$", "", value, flags=re.I)
    value = re.sub(r"\s*\((?:480|720|1080|1440|2160)p[^)]*\)\s*(?:v\d+)?\s*$", "", value, flags=re.I)
    value = re.sub(
        r"\s*[\[(](?:(?:English|ENG)\s*)?(?:Sub(?:bed)?|Dub(?:bed)?)[\])]\s*$",
        "", value, flags=re.I,
    )
    value = value.replace("_", " ").replace(".", " ")
    return re.sub(r"\s+", " ", value).strip(" -_")


def parse_episode(path: str | Path) -> EpisodeInfo:
    source = Path(path)
    raw = source.stem
    language = "Unknown"
    combined = f"{source.parent.name} {raw}"
    if re.search(r"\b(?:(?:english|eng)\s*)?dub(?:bed)?\b|\bdual[ ._-]*audio\b", combined, re.I):
        language = "Dub"
    elif re.search(r"\b(?:(?:english|eng)\s*)?sub(?:bed)?\b|\b(?:hard|soft)[ ._-]*sub(?:bed)?\b", combined, re.I):
        language = "Sub"

    cleaned = _clean_title(raw)
    youtube = re.match(r"^YouTube\s*-\s*S(\d{1,3})E(\d{1,4})\s*-\s*(.+)", raw, re.I)
    if youtube:
        return EpisodeInfo(_clean_title(youtube[3]), int(youtube[1]), int(youtube[2]), language, source.suffix.lower())
    patterns = [
        re.compile(r"^(?P<title>.+?)\s+S(?P<season>\d{1,3})\s*[-_. ]+\s*(?:E|EP)?(?P<episode>\d{1,4})\b", re.I),
        re.compile(r"^(?P<title>.+?)\s+S(?P<season>\d{1,3})E(?P<episode>\d{1,4})\b", re.I),
        re.compile(r"^(?P<title>.+?)\s+Season\s*(?P<season>\d{1,3})\s*[,._ -]*Episode\s*(?P<episode>\d{1,4})\b", re.I),
        re.compile(r"^(?P<title>.+?)\s*[-, ]+\s*(?:EP|Episode)\s*(?P<episode>\d{1,4})\b", re.I),
        re.compile(r"^(?P<title>.+?)\s+-\s+(?P<episode>\d{1,4})\b", re.I),
    ]
    match = next((pattern.search(cleaned) for pattern in patterns if pattern.search(cleaned)), None)
    if match:
        title = _clean_title(match.group("title"))
        season = int(match.groupdict().get("season") or 1)
        episode = int(match.group("episode"))
    else:
        title = _clean_title(source.parent.name if source.parent.name.lower().startswith("season ") else cleaned)
        season_match = re.search(r"Season\s*(\d+)", str(source.parent), re.I)
        episode_match = re.search(r"(?:EP|Episode|E)\s*(\d{1,4})(?!\d)", cleaned, re.I)
        season = int(season_match.group(1)) if season_match else 1
        episode = int(episode_match.group(1)) if episode_match else 0

    title = re.sub(
        r"\s*[\[(](?:(?:English|ENG)\s*)?(?:Sub(?:bed)?|Dub(?:bed)?)[\])]\s*",
        "", title, flags=re.I,
    ).strip()
    return EpisodeInfo(title or "Unsorted", season, episode, language, source.suffix.lower())


def safe_component(value: str) -> str:
    value = INVALID_WINDOWS_CHARS.sub("-", value).rstrip(" .")
    return re.sub(r"\s+", " ", value).strip() or "Unsorted"


def destination_for(path: str | Path, library_root: str | Path) -> Path:
    source = Path(path)
    info = parse_episode(source)
    title = safe_component(info.title)
    language = f" [{info.language}]" if info.language != "Unknown" else ""
    episode_label = f"S{info.season:02d}E{info.episode:02d}" if info.episode else f"S{info.season:02d}E00"
    filename = f"{title} - {episode_label}{language}{source.suffix.lower()}"
    return Path(library_root) / title / f"Season {info.season:02d}" / filename


def _same_file(left: Path, right: Path) -> bool:
    if not left.exists() or not right.exists() or left.stat().st_size != right.stat().st_size:
        return False
    def digest(path: Path) -> str:
        hasher = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
                hasher.update(chunk)
        return hasher.hexdigest()
    return digest(left) == digest(right)


def matching_subtitle_files(video_path: str | Path) -> list[Path]:
    video = Path(video_path)
    if not video.parent.exists():
        return []
    prefix = video.stem.casefold()
    return sorted(
        candidate for candidate in video.parent.iterdir()
        if candidate.is_file()
        and candidate.suffix.casefold() in SUBTITLE_EXTENSIONS
        and (candidate.stem.casefold() == prefix or candidate.stem.casefold().startswith(prefix + "."))
    )


def _publish_exclusive(source: Path, target: Path) -> None:
    """Make the final name visible atomically, without replacing a competing file."""
    if os.name == "nt":
        # Unlike shutil.move, Windows rename never falls back to an overwriting copy.
        os.rename(source, target)
    else:
        os.link(source, target)
        source.unlink()


def move_exclusive(source: Path, target: Path) -> None:
    """Move a file to an unused name, retaining the input until a cross-drive copy verifies."""
    try:
        _publish_exclusive(source, target)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV and getattr(exc, "winerror", None) != 17:
            raise

    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".aw-copy-") as scratch:
        staged = Path(scratch) / "payload.part"
        shutil.copy2(source, staged)
        if not _same_file(source, staged):
            raise OSError("The copy did not match the source. The original file was retained.")
        _publish_exclusive(staged, target)
    source.unlink()


def _move_matching_subtitles(source: Path, destination: Path, subtitles: list[Path]) -> None:
    moved = []
    try:
        for subtitle in subtitles:
            tail = subtitle.name[len(source.stem):]
            target = destination.with_name(destination.stem + tail)
            index = 2
            while True:
                try:
                    move_exclusive(subtitle, target)
                except FileExistsError:
                    target = destination.with_name(f"{destination.stem}.{index}{tail}")
                    index += 1
                else:
                    moved.append((subtitle, target))
                    break
    except OSError:
        for original, target in reversed(moved):
            move_exclusive(target, original)
        move_exclusive(destination, source)
        raise


def organize_file(path: str | Path, library_root: str | Path, dry_run: bool = False,
                  *, destination: str | Path | None = None) -> MoveResult:
    source = Path(path)
    if not source.exists() or source.suffix.lower() not in VIDEO_EXTENSIONS:
        return MoveResult(source, None, "ignored", "Not a supported video file")
    destination = Path(destination) if destination is not None else destination_for(source, library_root)
    try:
        if source.resolve() == destination.resolve():
            return MoveResult(source, destination, "unchanged")
    except FileNotFoundError:
        pass
    stem, suffix, index = destination.stem, destination.suffix, 2
    if not dry_run:
        subtitles = matching_subtitle_files(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
    while True:
        if destination.is_file() and _same_file(source, destination):
            return MoveResult(source, destination, "duplicate", "Identical destination already exists")
        if not destination.exists() and not any(
            destination.with_name(destination.name + sidecar).exists()
            for sidecar in (".source.json", ".youtube.json")
        ):
            if dry_run:
                return MoveResult(source, destination, "planned")
            try:
                move_exclusive(source, destination)
                break
            except FileExistsError:
                pass  # Another importer claimed this path since the existence check.
        destination = destination.with_name(f"{stem} ({index}){suffix}")
        index += 1
    _move_matching_subtitles(source, destination, subtitles)
    return MoveResult(source, destination, "moved")


def organize_files(paths: Iterable[str | Path], library_root: str | Path, dry_run: bool = False) -> list[MoveResult]:
    return [organize_file(path, library_root, dry_run=dry_run) for path in paths]


DOWNLOAD_STAGING_DIRECTORY = ".anime-watcher-downloads"


def scan_video_files(root: str | Path, *, strict: bool = False) -> list[Path]:
    base = Path(root)
    if not base.exists():
        return []
    files = []
    def failed(error):
        if strict:
            raise error

    for directory, folders, names in os.walk(base, onerror=failed):
        if Path(directory) == base:
            folders[:] = [name for name in folders if name not in {DOWNLOAD_STAGING_DIRECTORY, '.anime-watcher-state'}]
        files.extend(Path(directory) / name for name in names
                     if Path(name).suffix.lower() in VIDEO_EXTENSIONS and (Path(directory) / name).is_file())
    return sorted(files)
