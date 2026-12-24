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
# Older images installed this release without saving a checksum on the volume.
LEGACY_1_20_SHA256 = "1717dbd897243d9f665e8570077dbb80573288945d545f5928585c18429dfd31"
SHA256 = re.compile(r"[0-9a-f]{64}")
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


def official_checksum(release: dict, filename: str) -> str:
    version = release["tag_name"]
    manifest = f"difyctl-v{version}-checksums.txt"
    data = fetch_small(f"{RELEASES}/{version}/{manifest}")
    # sha256sum uses two spaces for text files and a space plus '*' for binary files.
    pattern = re.compile(rf"([0-9a-fA-F]{{64}})[ \t]+\*?{re.escape(filename)}")
    matches = [match[1].lower() for line in data.decode().splitlines()
               if (match := pattern.fullmatch(line))]
    if len(matches) != 1:
        raise ValueError(f"expected exactly one SHA-256 for {filename}")
    expected = matches[0]
    # Check both assets against GitHub's metadata when it supplies digests.
    digests = {manifest: hashlib.sha256(data).hexdigest(), filename: expected}
    for asset in release.get("assets", []):
        name = asset["name"]
        if name in digests and asset.get("digest") is not None:
            if asset["digest"] != f"sha256:{digests[name]}":
                raise ValueError(f"GitHub release digest mismatch for {name}")
    return expected


def matches_checksum(binary: Path, expected: str) -> bool:
    with binary.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == expected


def verified_package(package: Path) -> bool:
    try:
        checksum = package / "difyctl.sha256"
        if package.name == "1.20.0" and not checksum.exists():
            expected = LEGACY_1_20_SHA256
        else:
            with checksum.open("rb") as stream:
                expected = stream.read(65).decode("ascii")
            if not SHA256.fullmatch(expected):
                return False
        return matches_checksum(package / "difyctl", expected)
    except (OSError, UnicodeError):
        return False


def supports_device_login(help_text: str) -> bool:
    required = {"no_browser", "no_wait", "no_keyring", "resume"}
    # JSON help may still mention removed flags in examples. Check the actual schema.
    if help_text.lstrip().startswith("{"):
        fields = json.loads(help_text)["input"]["properties"]
        return isinstance(fields, dict) and required.issubset(fields)
    flags = set(re.findall(r"--[a-z0-9-]+", help_text))
    return all("--" + field.replace("_", "-") in flags for field in required)


def install_latest(root: Path, current: str) -> None:
    release = json.loads(fetch_small(LATEST))
    version = release["tag_name"]
    if release["draft"] or release["prerelease"] or not STABLE.fullmatch(version):
        return
    if unpack_version(version) <= unpack_version(current):
        return
    filename = f"difyctl-v{version}-linux-x64"
    expected = official_checksum(release, filename)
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
        if not matches_checksum(binary, expected):
            raise ValueError("difyctl checksum differs from the official SHA-256")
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
        if not supports_device_login(flags.stdout):
            raise ValueError("difyctl lacks required device login flags")
        # Only complete, tested packages acquire a version directory visible at startup.
        (package / "difyctl.sha256").write_text(expected, encoding="ascii")
        target = root / version
        if (target / "difyctl").is_file():
            # Repair a corrupt cache only after the replacement has passed every check.
            # Never replace files held by another container during a rolling deployment.
            with (target / "difyctl").open("rb") as old:
                fcntl.flock(old, fcntl.LOCK_EX | fcntl.LOCK_NB)
                target.rename(stage / "invalid")
        elif target.is_dir():
            target.rename(stage / "incomplete")
        package.rename(target)
        log.info("Installed difyctl %s", version)


def installed(root: Path, bundled: str | None) -> list[Path]:
    if not bundled or not STABLE.fullmatch(bundled) or not root.is_dir():
        return []
    return sorted((p for p in root.iterdir() if STABLE.fullmatch(p.name) and p.is_dir() and not p.is_symlink()
                   and unpack_version(p.name) > unpack_version(bundled) and (p / "difyctl").is_file()
                   and (p / "skills/difyctl/SKILL.md").is_file() and verified_package(p)),
                  key=lambda p: unpack_version(p.name), reverse=True)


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
