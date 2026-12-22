from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable

from . import UPDATE_CHANNEL, __version__


def _require_stable_build() -> None:
    if UPDATE_CHANNEL != "stable":
        raise RuntimeError("Public updates are disabled for this edition.")


GITHUB_RELEASE_API = "https://api.github.com/repos/CaptainKeat/anime-watcher/releases/latest"
GITHUB_RELEASES_URL = "https://github.com/CaptainKeat/anime-watcher/releases"
MAX_UPDATE_BYTES = 750 * 1024 * 1024
MAX_EXTRACTED_BYTES = 2 * 1024 * 1024 * 1024
MAX_ARCHIVE_FILES = 20_000
VERSION_PATTERN = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_update_helper_process: subprocess.Popen | None = None


@dataclass(frozen=True)
class ReleaseAsset:
    name: str
    url: str
    size: int
    sha256: str


@dataclass(frozen=True)
class ReleaseInfo:
    version: str
    tag: str
    name: str
    notes: str
    published_at: str
    html_url: str
    asset: ReleaseAsset


@dataclass(frozen=True)
class StagedUpdate:
    release: ReleaseInfo
    archive_path: Path
    payload_root: Path
    receipt_path: Path


def version_tuple(value: str) -> tuple[int, int, int]:
    match = VERSION_PATTERN.fullmatch(str(value).strip())
    if not match:
        raise ValueError(f"Unsupported release version: {value}")
    return tuple(int(part) for part in match.groups())


def is_newer_version(candidate: str, current: str) -> bool:
    return version_tuple(candidate) > version_tuple(current)


def _open(request, timeout: int = 30):
    return urllib.request.urlopen(request, timeout=timeout)


def fetch_latest_release(open_url: Callable = _open) -> ReleaseInfo:
    _require_stable_build()
    request = urllib.request.Request(
        GITHUB_RELEASE_API,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "Anime-Watcher-Updater",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with open_url(request, timeout=30) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if payload.get("draft") or payload.get("prerelease"):
        raise ValueError("GitHub returned a non-stable release.")
    tag = str(payload.get("tag_name") or "")
    version_tuple(tag)
    version = tag.removeprefix("v")
    expected_name = f"Anime-Watcher-v{version}-Windows.zip"
    asset_row = next((row for row in payload.get("assets", []) if row.get("name") == expected_name), None)
    if not asset_row:
        raise ValueError(f"Release {tag} does not contain {expected_name}.")
    digest = str(asset_row.get("digest") or "")
    if not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest):
        raise ValueError("The Windows release asset does not have a GitHub SHA-256 digest.")
    size = int(asset_row.get("size") or 0)
    if size <= 0 or size > MAX_UPDATE_BYTES:
        raise ValueError("The Windows release asset has an invalid size.")
    url = str(asset_row.get("browser_download_url") or "")
    if not url.startswith("https://github.com/CaptainKeat/anime-watcher/releases/download/"):
        raise ValueError("The Windows release asset URL is not from the official repository.")
    return ReleaseInfo(
        version=version,
        tag=tag,
        name=str(payload.get("name") or tag),
        notes=str(payload.get("body") or ""),
        published_at=str(payload.get("published_at") or ""),
        html_url=str(payload.get("html_url") or GITHUB_RELEASES_URL),
        asset=ReleaseAsset(expected_name, url, size, digest.split(":", 1)[1].lower()),
    )


def update_data_root() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir()))
    root = base / "AnimeWatcher" / "updates"
    root.mkdir(parents=True, exist_ok=True)
    return root


def application_install_dir() -> Path:
    if not getattr(sys, "frozen", False):
        raise RuntimeError("Automatic installation is available only in the packaged Windows app.")
    return Path(sys.executable).resolve().parent


def _safe_archive_members(archive: zipfile.ZipFile, destination: Path) -> list[zipfile.ZipInfo]:
    members = archive.infolist()
    if not members or len(members) > MAX_ARCHIVE_FILES:
        raise ValueError("The update archive has an invalid file count.")
    if sum(max(0, item.file_size) for item in members) > MAX_EXTRACTED_BYTES:
        raise ValueError("The update archive is too large after extraction.")
    root = destination.resolve()
    for item in members:
        path = PurePosixPath(item.filename)
        if path.is_absolute() or not path.parts or ".." in path.parts or ":" in path.parts[0]:
            raise ValueError("The update archive contains an unsafe path.")
        if (item.external_attr >> 16) & 0o170000 == 0o120000:
            raise ValueError("The update archive contains an unsupported symbolic link.")
        target = (destination / Path(*path.parts)).resolve()
        if target != root and root not in target.parents:
            raise ValueError("The update archive escapes its staging directory.")
    return members


def _extract_verified_archive(archive_path: Path, destination: Path) -> Path:
    destination.mkdir(parents=True, exist_ok=False)
    with zipfile.ZipFile(archive_path) as archive:
        members = _safe_archive_members(archive, destination)
        archive.extractall(destination, members)
    payload = destination / "Anime Watcher"
    if not (payload / "Anime Watcher.exe").is_file() or not (payload / "_internal").is_dir():
        raise ValueError("The update archive does not contain a complete Anime Watcher package.")
    return payload


def stage_update(
    release: ReleaseInfo,
    install_dir: Path,
    progress: Callable[[int, int], None] | None = None,
    open_url: Callable = _open,
) -> StagedUpdate:
    _require_stable_build()
    version_tuple(release.version)
    if Path(release.asset.name).name != release.asset.name:
        raise ValueError("Invalid update filename.")
    install_dir = install_dir.resolve()
    install_parent = install_dir.parent
    if not install_dir.is_dir() or not (install_dir / "Anime Watcher.exe").is_file():
        raise ValueError("The current Anime Watcher installation could not be identified.")
    probe = install_parent / f".anime-watcher-update-write-test-{uuid.uuid4().hex}"
    try:
        probe.write_bytes(b"")
    finally:
        probe.unlink(missing_ok=True)
    attempt = update_data_root() / release.version / f"{int(time.time())}-{uuid.uuid4().hex[:8]}"
    attempt.mkdir(parents=True, exist_ok=False)
    try:
        return _prepare_attempt(release, install_dir, attempt, progress, open_url)
    except Exception:
        shutil.rmtree(attempt, ignore_errors=True)
        raise


def _prepare_attempt(release, install_dir, attempt, progress, open_url):
    partial = attempt / f"{release.asset.name}.part"
    archive_path = attempt / release.asset.name
    request = urllib.request.Request(
        release.asset.url,
        headers={"Accept": "application/octet-stream", "User-Agent": "Anime-Watcher-Updater"},
    )
    digest = hashlib.sha256()
    received = 0
    with open_url(request, timeout=60) as response, partial.open("wb") as output:
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            received += len(chunk)
            if received > release.asset.size or received > MAX_UPDATE_BYTES:
                raise ValueError("The update download exceeded its declared size.")
            digest.update(chunk)
            output.write(chunk)
            if progress:
                progress(received, release.asset.size)
    if received != release.asset.size:
        raise ValueError(f"The update download was incomplete ({received} of {release.asset.size} bytes).")
    if digest.hexdigest().lower() != release.asset.sha256:
        raise ValueError("The downloaded update did not match GitHub's SHA-256 digest.")
    partial.replace(archive_path)
    extracted = _extract_verified_archive(archive_path, attempt / "extracted")
    candidate = install_dir.parent / f"{install_dir.name}.update-{release.version}-{uuid.uuid4().hex[:8]}"
    candidate.mkdir(exist_ok=False)
    try:
        shutil.copytree(extracted, candidate, dirs_exist_ok=True)
        if not (candidate / "Anime Watcher.exe").is_file():
            raise ValueError("The staged update copy is incomplete.")
    except Exception:
        shutil.rmtree(candidate, ignore_errors=True)
        raise
    # The retry path uses the staged copy directly. Keep the verified ZIP until restart.
    shutil.rmtree(attempt / "extracted", ignore_errors=True)
    return StagedUpdate(release, archive_path, candidate, update_data_root() / "last-result.json")


def _helper_script() -> str:
    return r'''param(
    [Parameter(Mandatory=$true)][int]$ParentPid,
    [Parameter(Mandatory=$true)][string]$Payload,
    [Parameter(Mandatory=$true)][string]$Target,
    [Parameter(Mandatory=$true)][string]$Backup,
    [Parameter(Mandatory=$true)][string]$Receipt,
    [Parameter(Mandatory=$true)][string]$Version,
    [Parameter(Mandatory=$true)][string]$Ready
)
$ErrorActionPreference = "Stop"
$movedOld = $false
$rolledBack = $false
$launched = $false
try {
    $targetParent = (Resolve-Path -LiteralPath (Split-Path -Parent $Target)).Path
    $payloadParent = (Resolve-Path -LiteralPath (Split-Path -Parent $Payload)).Path
    if (-not $targetParent.Equals($payloadParent, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "The staged package is not beside the current installation."
    }
    if (-not (Test-Path -LiteralPath (Join-Path $Payload "Anime Watcher.exe"))) {
        throw "The staged package is incomplete."
    }
    if (Test-Path -LiteralPath $Backup) {
        throw "The rollback backup path already exists."
    }
    Set-Content -LiteralPath $Ready -Value "ready" -Encoding UTF8
    $parentProcess = Get-Process -Id $ParentPid -ErrorAction SilentlyContinue
    if ($parentProcess) {
        Wait-Process -Id $ParentPid -Timeout 120 -ErrorAction Stop
    }
    if (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue) {
        throw "Anime Watcher did not exit before the update deadline."
    }
    Move-Item -LiteralPath $Target -Destination $Backup
    $movedOld = $true
    try {
        Move-Item -LiteralPath $Payload -Destination $Target
    } catch {
        if (-not (Test-Path -LiteralPath $Target) -and (Test-Path -LiteralPath $Backup)) {
            Move-Item -LiteralPath $Backup -Destination $Target
            $movedOld = $false
            $rolledBack = $true
        }
        throw
    }
    $replacement = Start-Process -FilePath (Join-Path $Target "Anime Watcher.exe") -PassThru
    if ($replacement.WaitForExit(1500) -and $replacement.ExitCode -ne 0) {
        throw "The updated application exited during startup with code $($replacement.ExitCode)."
    }
    $launched = $true
    @{success=$true;version=$Version;target=$Target;backup=$Backup;attempt=$PSScriptRoot;installed_at=(Get-Date).ToString("o");reported=$false} |
        ConvertTo-Json | Set-Content -LiteralPath $Receipt -Encoding UTF8
} catch {
    $failure = $_.Exception.Message
    if ($movedOld -and -not $launched -and (Test-Path -LiteralPath $Backup)) {
        try {
            if ((Test-Path -LiteralPath $Target) -and -not (Test-Path -LiteralPath $Payload)) {
                Move-Item -LiteralPath $Target -Destination $Payload
            }
            if (-not (Test-Path -LiteralPath $Target)) {
                Move-Item -LiteralPath $Backup -Destination $Target
                $rolledBack = $true
            }
        } catch { $failure += " Recovery failed. " + $_.Exception.Message }
    }
    try {
        @{success=$false;version=$Version;error=$failure;rolled_back=$rolledBack;target=$Target;reported=$false} |
            ConvertTo-Json | Set-Content -LiteralPath $Receipt -Encoding UTF8
    } catch { Write-Warning "Unable to save update status." }
    if (-not $launched -and (-not $movedOld -or $rolledBack) -and -not (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue) -and
        (Test-Path -LiteralPath (Join-Path $Target "Anime Watcher.exe"))) {
        Start-Process -FilePath (Join-Path $Target "Anime Watcher.exe")
    }
    exit 1
}
'''


def _start_update_helper(command: list[str], ready: Path, log: Path) -> subprocess.Popen:
    # DETACHED_PROCESS causes Windows PowerShell 5.1 to exit successfully without
    # executing -File. CREATE_NO_WINDOW keeps it hidden and lets it outlive us.
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    environment = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    with log.open("ab") as output:
        process = subprocess.Popen(
            command, close_fds=True, creationflags=flags, cwd=str(log.parent),
            stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
            env=environment,
        )
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        result = process.poll()
        if result is not None:
            raise RuntimeError(f"The update helper exited before starting (code {result}). See {log}")
        if ready.is_file():
            return process
        time.sleep(0.05)
    process.terminate()
    process.wait(timeout=5)
    raise RuntimeError(f"The update helper did not become ready. Anime Watcher will stay open. See {log}")


def launch_staged_update(staged: StagedUpdate, current_version: str) -> Path:
    global _update_helper_process
    _require_stable_build()
    install_dir = application_install_dir()
    if staged.payload_root.parent.resolve() != install_dir.parent.resolve():
        raise ValueError("The staged update is not beside the current installation.")
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if not powershell.is_file():
        raise RuntimeError("Windows PowerShell is required to install the update safely.")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = install_dir.parent / f"{install_dir.name}.previous-{current_version}-{stamp}"
    if backup.exists():
        raise FileExistsError(f"Update backup already exists: {backup}")
    script = staged.archive_path.parent / "apply-update.ps1"
    ready = script.with_name(f"helper-ready-{uuid.uuid4().hex}.txt")
    log = script.with_name("apply-update.log")
    script.write_text(_helper_script(), encoding="utf-8")
    command = [
        str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive",
        "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", str(script),
        "-ParentPid", str(os.getpid()), "-Payload", str(staged.payload_root),
        "-Target", str(install_dir), "-Backup", str(backup),
        "-Receipt", str(staged.receipt_path), "-Version", staged.release.version,
        "-Ready", str(ready),
    ]
    _update_helper_process = _start_update_helper(command, ready, log)
    return backup


def read_update_receipt() -> dict | None:
    if UPDATE_CHANNEL != "stable" or not getattr(sys, "frozen", False):
        return None
    path = update_data_root() / "last-result.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("reported"):
        return None
    if "target" in payload:
        if payload["target"] != str(application_install_dir()):
            return None
    else:
        # Older installers identified a successful target only by its adjacent backup.
        backup = payload.get("backup")
        install = application_install_dir()
        if (not isinstance(backup, str) or Path(backup).parent != install.parent
                or not Path(backup).name.startswith(install.name + ".previous-")):
            return None
    if payload.get("success") and payload.get("version") != __version__:
        return None
    return payload


def _ordinary_directory(folder: Path) -> bool:
    return folder.is_dir() and not folder.is_symlink() and not getattr(folder.stat(), "st_file_attributes", 0) & 0x400


def _rollback_fingerprint(folder: Path) -> str | None:
    # Never rotate a manually named copy, a linked directory or a changed backup.
    if not _ordinary_directory(folder) or {p.name for p in folder.iterdir()} != {"Anime Watcher.exe", "_internal"}:
        return None
    if not (folder / "Anime Watcher.exe").is_file() or not (folder / "_internal").is_dir():
        return None
    digest = hashlib.sha256()
    for parent, dirs, files in os.walk(folder, onerror=_raise_walk_error):
        dirs.sort()
        for name in dirs + sorted(files):
            item = Path(parent) / name
            stat = item.lstat()
            if item.is_symlink() or getattr(stat, "st_file_attributes", 0) & 0x400:
                return None
            digest.update(repr((item.relative_to(folder).parts, stat.st_size, stat.st_mtime_ns)).encode("utf-8"))
            if item.is_file():
                with item.open("rb") as source:
                    digest.update(hashlib.file_digest(source, "sha256").digest())
    return digest.hexdigest()


def _raise_walk_error(error):
    raise error


def cleanup_confirmed_update(receipt: dict) -> None:
    """Run off the UI thread only after the matching installed build starts."""
    if (UPDATE_CHANNEL != "stable" or not receipt.get("success")
            or receipt.get("version") != __version__ or not getattr(sys, "frozen", False)):
        return
    install = application_install_dir()
    if receipt.get("target") != str(install):
        return
    root = update_data_root()
    if not _ordinary_directory(root):
        return
    # In-process failures clean up immediately. Recover partial downloads left by a hard exit.
    stale = time.time() - 7 * 86400
    for version_dir in root.iterdir():
        if not VERSION_PATTERN.fullmatch(version_dir.name) or not _ordinary_directory(version_dir):
            continue
        for directory in version_dir.iterdir():
            if not re.fullmatch(r"\d+-[0-9a-f]{8}", directory.name) or not _ordinary_directory(directory):
                continue
            partial = directory / f"Anime-Watcher-v{version_dir.name}-Windows.zip.part"
            if partial.is_file() and not partial.is_symlink() and partial.stat().st_mtime < stale:
                partial.unlink(missing_ok=True)
    attempt = Path(receipt.get("attempt") or "")
    if (attempt.parent == root / __version__ and re.fullmatch(r"\d+-[0-9a-f]{8}", attempt.name)
            and _ordinary_directory(attempt.parent) and _ordinary_directory(attempt)):
        (attempt / f"Anime-Watcher-v{__version__}-Windows.zip").unlink(missing_ok=True)
    backup = Path(receipt.get("backup") or "")
    def eligible(path):
        return (path.parent == install.parent and re.fullmatch(
            re.escape(install.name) + r"\.previous-\d+\.\d+\.\d+-\d{8}-\d{6}", path.name))
    if not eligible(backup):
        return
    fingerprint = _rollback_fingerprint(backup)
    if not fingerprint:
        return
    record = root / ("rollback-" + hashlib.sha256(str(install).encode()).hexdigest()[:24] + ".json")
    try:
        previous = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = {}
    if isinstance(previous, dict) and isinstance(previous.get("backup"), str):
        old = Path(previous["backup"])
        if old != backup and eligible(old) and previous.get("fingerprint") and _rollback_fingerprint(old) == previous["fingerprint"]:
            shutil.rmtree(old)
    temp = record.with_suffix(".tmp")
    temp.write_text(json.dumps(dict(backup=str(backup), fingerprint=fingerprint)), encoding="utf-8")
    temp.replace(record)


def mark_update_receipt_reported(payload: dict) -> None:
    path = update_data_root() / "last-result.json"
    updated = dict(payload)
    updated["reported"] = True
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(updated, indent=2), encoding="utf-8")
    temporary.replace(path)
