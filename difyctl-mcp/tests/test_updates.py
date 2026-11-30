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
    assert len(release[0]) == 3
    os.utime(root / '.last-check', (1, 1))
    assert updates.daily_check(root, '1.19.0')[0] == package
    assert release[0][3:] == [updates.LATEST]
    assert updates.installed(root, '1.21.0') == []


def test_failed_checksum_cannot_publish_and_retry_after_one_day(tmp_path, release):
    root = tmp_path / 'releases'
    _, files = release
    url = updates.RELEASES + '/1.20.0/difyctl-v1.20.0-linux-x64'
    original = files[url]
    files[url] = b'wrong bytes'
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
