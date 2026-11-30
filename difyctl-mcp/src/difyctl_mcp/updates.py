"""Install verified stable difyctl releases alongside the bundled CLI on the data volume."""
import asyncio
from contextlib import contextmanager
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from http.client import IncompleteRead
from pathlib import Path
from urllib.request import urlopen

LATEST = "https://api.github.com/repos/langgenius/dify/releases/latest"
RELEASES = "https://github.com/langgenius/dify/releases/download"
# Reviewed Linux x64 release digests shipped in the image. Upstream metadata cannot add pins.
LINUX_X64_SHA256 = {
    "1.20.0": "1717dbd897243d9f665e8570077dbb80573288945d545f5928585c18429dfd31",
}
DAY = 24 * 3600
STABLE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+", re.ASCII)
log = logging.getLogger(__name__)


def unpack_version(version: str) -> tuple[int, ...]:
    return tuple(map(int, version.split(".")))


def cli_version(binary: str, home: Path) -> str | None:
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(home), "DIFY_CONFIG_DIR": str(home / "probe"), "DIFY_OUTPUT": "json"}
    try:
        output = subprocess.run([binary, "version", "--json"], capture_output=True, timeout=30, env=env, check=True)
        return json.loads(output.stdout)["client"]["version"]
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None


def fetch_small(url: str) -> bytes:
    with urlopen(url, timeout=30) as response:
        data = response.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise ValueError("release metadata exceeds size limit")
    return data


def matches_pin(binary: Path, version: str) -> bool:
    expected = LINUX_X64_SHA256.get(version)
    if expected is None:
        return False
    with binary.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == expected


def install_latest(root: Path, current: str) -> None:
    release = json.loads(fetch_small(LATEST))
    version = release["tag_name"]
    if release["draft"] or release["prerelease"] or not STABLE.fullmatch(version):
        return
    if unpack_version(version) <= unpack_version(current):
        return
    if version not in LINUX_X64_SHA256:
        log.info("New difyctl %s is available and awaiting a reviewed SHA-256 pin", version)
        return
    filename = f"difyctl-v{version}-linux-x64"
    base = f"{RELEASES}/{version}"
    with tempfile.TemporaryDirectory(dir=root, prefix=".stage-") as tmp:
        stage = Path(tmp)
        package = stage / "package"
        package.mkdir()
        binary = package / "difyctl"
        with urlopen(f"{base}/{filename}", timeout=60) as response, binary.open("wb") as dest:
            while chunk := response.read(1024 * 1024):
                dest.write(chunk)
                if dest.tell() > 256 * 1024 * 1024:
                    raise ValueError("difyctl binary exceeds 256 MiB")
        if not matches_pin(binary, version):
            raise ValueError("difyctl checksum differs from the reviewed SHA-256 pin")
        binary.chmod(0o500)
        if cli_version(str(binary), stage) != version:
            raise ValueError("downloaded CLI did not report the release version")
        env = {"PATH": os.defpath, "HOME": tmp, "DIFY_CONFIG_DIR": str(stage / "probe")}
        skills = package / "skills"
        subprocess.run([binary, "install", "skills", skills, "--json"], env=env, cwd=stage,
                       capture_output=True, check=True, timeout=60)
        if not (skills / "difyctl/SKILL.md").is_file():
            raise ValueError("difyctl skill was not installed")
        flags = subprocess.run([binary, "login", "--help"], env=env, capture_output=True, text=True, check=True, timeout=30)
        if not all(flag in flags.stdout for flag in ("--no-browser", "--no-wait", "--no-keyring", "--resume")):
            raise ValueError("difyctl lacks required device login flags")
        # Only complete, tested packages acquire a version directory visible at startup.
        package.rename(root / version)
        log.info("Installed difyctl %s", version)


def installed(root: Path, bundled: str | None) -> list[Path]:
    if not bundled or not STABLE.fullmatch(bundled) or not root.is_dir():
        return []
    return sorted((p for p in root.iterdir() if p.name in LINUX_X64_SHA256 and p.is_dir()
                   and unpack_version(p.name) > unpack_version(bundled) and (p / "difyctl").is_file()
                   and (p / "skills/difyctl/SKILL.md").is_file()), key=lambda p: unpack_version(p.name), reverse=True)


@contextmanager
def pin(package: Path):
    """A rolling replacement can briefly have two containers using this volume."""
    with (package / "difyctl").open("rb") as binary:
        fcntl.flock(binary, fcntl.LOCK_SH)
        if not package.is_dir():
            raise FileNotFoundError(package)
        yield


def prune(root: Path) -> None:
    for package in installed(root, "0.0.0")[2:]:
        with (package / "difyctl").open("rb") as binary:
            try:
                fcntl.flock(binary, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            shutil.rmtree(package)


def daily_check(root: Path, bundled: str) -> tuple[Path | None, float]:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # The lock serializes checks during container replacement. The timestamp survives restarts.
    with (root / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        marker = root / ".last-check"
        now = time.time()
        last = marker.stat().st_mtime if marker.exists() else 0
        packages = installed(root, bundled)
        if last > now or now - last >= DAY:
            marker.touch()
            last = now
            try:
                # A hard container stop may have interrupted a previous staging download.
                for stage in root.glob(".stage-*"):
                    shutil.rmtree(stage)
                install_latest(root, packages[0].name if packages else bundled)
                prune(root)
            except (OSError, IncompleteRead, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
                log.warning("Daily difyctl update failed: %s", exc)
            packages = installed(root, bundled)
        return (packages[0] if packages else None), max(1, last + DAY - time.time())


async def monitor(root: Path, bundled: str, activate):
    while True:
        delay = DAY
        try:
            package, delay = await asyncio.to_thread(daily_check, root, bundled)
            if package:
                await activate(package)
        except Exception:
            log.exception("Daily difyctl check failed")
        await asyncio.sleep(delay)
