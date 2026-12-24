import asyncio
import hashlib
import io
import json
import os
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from difyctl_mcp import updates
from difyctl_mcp.app import ReleaseGate
from difyctl_mcp.service import RWLock
from conftest import Live


@pytest.fixture
def release(monkeypatch):
    program = b'''#!/bin/sh
case "$1" in
    version) echo '{"client":{"version":"1.20.0"}}' ;;
    install) mkdir -p "$3/difyctl" && echo 'updated guide' > "$3/difyctl/SKILL.md" ;;
    login) echo '--no-browser --no-wait --no-keyring --resume' ;;
esac
'''
    digest = hashlib.sha256(program).hexdigest()
    base = updates.RELEASES + '/1.20.0/'
    files = {updates.LATEST: json.dumps({'tag_name': '1.20.0', 'draft': False, 'prerelease': False}).encode(),
             base + 'difyctl-v1.20.0-checksums.txt': f'{digest}  difyctl-v1.20.0-linux-x64\n'.encode(),
             base + 'difyctl-v1.20.0-linux-x64': program}
    requests = []

    def fetch(url, timeout):
        requests.append(url)
        return io.BytesIO(files[url])

    monkeypatch.setattr(updates, 'urlopen', fetch)
    return requests, files


def test_verified_install_once_across_concurrent_checks_and_restart(tmp_path, release):
    root = tmp_path / 'releases'
    with ThreadPoolExecutor(2) as pool:
        checks = list(pool.map(lambda _: updates.daily_check(root, '1.19.0'), range(2)))
    package = root / '1.20.0'
    assert all(path == package and 0 < delay <= updates.DAY for path, delay in checks)
    assert (package / 'skills/difyctl/SKILL.md').read_text().strip() == 'updated guide'
    base = updates.RELEASES + '/1.20.0/difyctl-v1.20.0-'
    assert release[0] == [updates.LATEST, base + 'checksums.txt', base + 'linux-x64']
    assert updates.verified_package(package)
    os.utime(root / '.last-check', (1, 1))
    assert updates.daily_check(root, '1.19.0')[0] == package
    assert release[0][3:] == [updates.LATEST]
    assert updates.installed(root, '1.21.0') == []


def test_login_help_uses_schema_instead_of_stale_examples():
    fields = dict.fromkeys(['no_browser', 'no_wait', 'no_keyring', 'resume'], {})
    help_data = {'input': {'properties': fields}, 'examples': ['--no-browser --no-wait --no-keyring --resume']}
    assert updates.supports_device_login(json.dumps(help_data))
    del fields['resume']
    assert not updates.supports_device_login(json.dumps(help_data))


def publish_next(files, program):
    base = updates.RELEASES + '/1.21.0/difyctl-v1.21.0-'
    digest = hashlib.sha256(program).hexdigest()
    files[updates.LATEST] = json.dumps({'tag_name': '1.21.0', 'draft': False, 'prerelease': False}).encode()
    files[base + 'linux-x64'] = program
    files[base + 'checksums.txt'] = (
        f'{"0" * 64}  difyctl-v1.21.0-linux-arm64\n{digest}  difyctl-v1.21.0-linux-x64\n'
    ).encode()


def test_upgrade_to_new_stable_without_code_changes(tmp_path, release):
    _, files = release
    previous, _ = updates.daily_check(tmp_path, '1.19.0')
    program = (previous / 'difyctl').read_bytes().replace(b'1.20.0', b'1.21.0')
    publish_next(files, program)
    os.utime(tmp_path / '.last-check', (1, 1))
    package, _ = updates.daily_check(tmp_path, '1.19.0')
    assert package.name == '1.21.0'
    assert updates.verified_package(package)
    assert previous.is_dir()
    (package / 'difyctl').chmod(0o700)
    (package / 'difyctl').write_bytes(b'corrupted')
    assert not updates.verified_package(package)
    assert updates.installed(tmp_path, '1.19.0') == [previous]
    os.utime(tmp_path / '.last-check', (1, 1))
    assert updates.daily_check(tmp_path, '1.19.0')[0] == package
    assert updates.verified_package(package)


@pytest.mark.parametrize('replacement', [b'1.20.0', b'--resume', b'SKILL.md'])
def test_incompatible_update_keeps_previous_package(tmp_path, release, replacement):
    _, files = release
    previous, _ = updates.daily_check(tmp_path, '1.19.0')
    program = (previous / 'difyctl').read_bytes()
    if replacement != b'1.20.0':
        program = program.replace(b'1.20.0', b'1.21.0').replace(replacement, b'missing')
    publish_next(files, program)
    os.utime(tmp_path / '.last-check', (1, 1))
    assert updates.daily_check(tmp_path, '1.19.0')[0] == previous
    assert not (tmp_path / '1.21.0').exists()
    assert not list(tmp_path.glob('.stage-*'))


@pytest.mark.parametrize('problem', ['missing', 'duplicate', 'bad-hash', 'wrong-name', 'binary-digest', 'manifest-digest'])
def test_bad_manifest_prevents_binary_download(tmp_path, release, problem):
    requests, files = release
    base = updates.RELEASES + '/1.20.0/'
    manifest = base + 'difyctl-v1.20.0-checksums.txt'
    if problem == 'missing':
        del files[manifest]
    elif problem == 'duplicate':
        files[manifest] *= 2
    elif problem == 'bad-hash':
        files[manifest] = b'xyz  difyctl-v1.20.0-linux-x64\n'
    elif problem == 'wrong-name':
        files[manifest] = files[manifest].replace(b'x64', b'x64.bak')
    else:
        metadata = json.loads(files[updates.LATEST])
        suffix = 'linux-x64' if problem == 'binary-digest' else 'checksums.txt'
        metadata['assets'] = [{'name': 'difyctl-v1.20.0-' + suffix, 'digest': 'sha256:' + '0' * 64}]
        files[updates.LATEST] = json.dumps(metadata).encode()
    assert updates.daily_check(tmp_path, '1.19.0')[0] is None
    assert requests == [updates.LATEST, manifest]


def test_legacy_cache_without_saved_checksum(tmp_path, release, monkeypatch):
    package, _ = updates.daily_check(tmp_path, '1.19.0')
    checksum = package / 'difyctl.sha256'
    monkeypatch.setattr(updates, 'LEGACY_1_20_SHA256', checksum.read_text())
    checksum.unlink()
    assert updates.verified_package(package)


@pytest.mark.parametrize('cached_version', ['1.20.0', '1.21.0'])
def test_restart_skips_untrusted_cache_before_version_probe(settings, cached_version, release, monkeypatch):
    root = settings.data_dir / 'cli-releases'
    binary = root / cached_version / 'difyctl'
    skills = binary.parent / 'skills/difyctl'
    skills.mkdir(parents=True)
    (skills / 'SKILL.md').touch()
    binary.write_bytes(b'unapproved cached bytes')
    (root / '.last-check').touch()
    original = updates.cli_version
    def version_probe(path, home):
        assert path != str(binary), 'cached CLI probed before digest verification'
        return original(path, home)
    monkeypatch.setattr(updates, 'cli_version', version_probe)
    settings.auto_update = True
    server = Live(settings)
    try:
        assert server.http.get('/health').json()['difyctl'] == '1.19.0'
    finally:
        server.close()


def test_failed_checksum_cannot_publish_and_retry_after_one_day(tmp_path, release, monkeypatch):
    root = tmp_path / 'releases'
    _, files = release
    url = updates.RELEASES + '/1.20.0/difyctl-v1.20.0-linux-x64'
    original = files[url]
    files[url] = b'wrong bytes'
    with monkeypatch.context() as patch:
        patch.setattr(updates.subprocess, 'run', lambda *a, **kw: pytest.fail('unverified CLI was executed'))
        assert updates.daily_check(root, '1.19.0')[0] is None
    assert not updates.installed(root, '1.19.0')
    files[url] = original
    assert updates.daily_check(root, '1.19.0')[0] is None
    os.utime(root / '.last-check', (1, 1))
    assert updates.daily_check(root, '1.19.0')[0].name == '1.20.0'


def test_prune_keeps_in_use_release(tmp_path, release):
    root = tmp_path / "releases"
    package, _ = updates.daily_check(root, "1.19.0")
    for version in ("1.21.0", "1.22.0"):
        shutil.copytree(package, root / version)
    with updates.pin(package):
        updates.prune(root)
        assert package.is_dir()
    updates.prune(root)
    assert not package.exists()
    assert [p.name for p in updates.installed(root, "1.19.0")] == ["1.22.0", "1.21.0"]


def test_release_switch_drains_calls_without_blocking_health():
    async def scenario():
        gate = RWLock()
        entered, finish = asyncio.Event(), asyncio.Event()
        version = 'previous'

        async def app(scope, receive, send):
            if scope['path'] == '/health':
                return
            entered.set()
            await finish.wait()
            assert version == 'previous'

        async def activate():
            nonlocal version
            async with gate.write():
                version = 'updated'

        wrapper = ReleaseGate(app, gate)
        call = asyncio.create_task(wrapper({'type': 'http', 'path': '/mcp', 'method': 'POST'}, None, None))
        await entered.wait()
        update = asyncio.create_task(activate())
        await asyncio.sleep(0)
        assert not update.done()
        await asyncio.wait_for(wrapper({'type': 'http', 'path': '/health'}, None, None), 1)
        finish.set()
        await asyncio.gather(call, update)
        assert version == 'updated'

    asyncio.run(scenario())


def test_live_activation_and_offline_restart(settings, release, monkeypatch):
    settings.auto_update = True
    check = updates.install_latest
    allow_download = threading.Event()

    def wait_for_download(root, current):
        assert allow_download.wait(5)
        check(root, current)

    monkeypatch.setattr(updates, 'install_latest', wait_for_download)
    server = Live(settings)
    try:
        assert server.http.get('/health').json()['difyctl'] == '1.19.0'
        allow_download.set()
        deadline = time.monotonic() + 5
        while server.http.get('/health').json()['difyctl'] != '1.20.0':
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert server.server.config.app.state.login.runner.binary.endswith('/1.20.0/difyctl')
    finally:
        allow_download.set()
        server.close()
    restart = Live(settings)
    try:
        assert restart.http.get('/health').json()['difyctl'] == '1.20.0'
        assert release[0].count(updates.LATEST) == 1
    finally:
        restart.close()
