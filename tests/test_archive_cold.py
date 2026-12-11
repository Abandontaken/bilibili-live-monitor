import hashlib
import json
import os
from pathlib import Path

import pytest

from bilibili_live_monitor import archive_cold, archive_daily


def fixture(tmp_path):
    source = tmp_path / 'clip.mkv'
    roots = tmp_path / 'sessions'
    roots.mkdir()
    volume = tmp_path / 'volume'
    volume.mkdir()
    checksum = hashlib.sha256(b'recording').hexdigest()
    info = {'size': 9, 'mtime_ns': 5000000000}
    item = {'source': str(source), 'action': 'skip', 'reason': 'missing_original',
            'source_stat': info, 'legacy_row': {'sha256': checksum}}
    entry = {'kind': 'original', 'source_stat': info, 'media_stat': info,
             'sha256': checksum, 'source_sha256': checksum}
    ledger = {'version': 1, 'volume_uuid': 'test', 'files': {str(source): entry}}
    ledger_path = tmp_path / 'ledger.json'
    ledger_path.write_text(json.dumps(ledger))
    return item, roots, volume, ledger, ledger_path


def test_hourly_recognizes_offline_and_checks_mounted_media(tmp_path, monkeypatch):
    item, roots, volume, ledger, ledger_path = fixture(tmp_path)
    monkeypatch.setattr(archive_daily, 'plan', lambda _: [dict(item)])
    report = archive_daily.run([roots], trash_originals=True, cold_ledger=ledger_path, cold_volume=volume)
    assert report['cold_storage'] == {'offline': 1}
    assert report['inventory'] == {'cold_archived': 1}
    assert report['planned'] == 0
    monkeypatch.setattr(Path, 'is_mount', lambda self: self == volume)
    monkeypatch.setattr(archive_cold, 'volume_device', lambda *_: volume.stat().st_dev)
    report = archive_daily.run([roots], cold_ledger=ledger_path, cold_volume=volume)
    assert report['cold_storage'] == {'missing': 1}
    target = archive_cold.object_path(volume, item['source'], 'original')
    target.parent.mkdir(parents=True)
    target.write_bytes(b'recording')
    report = archive_daily.run([roots], cold_ledger=ledger_path, cold_volume=volume)
    assert report['cold_storage'] == {'present': 1}
    assert archive_cold.cold_status({**item, 'reason': 'referenced_by_unfinished_session'}, ledger) is None
    assert archive_cold.cold_status({**item, 'legacy_row': {'sha256': 'changed'}}, ledger) is None
    Path(item['source']).write_bytes(b'recording')
    assert archive_cold.cold_status(item, ledger) is None


def test_copies_without_overwriting_and_can_restore_mtime(tmp_path):
    original = tmp_path / 'original'
    original.write_bytes(b'recording')
    backup = tmp_path / 'cold' / 'clip'
    checksum = archive_cold.digest(original)
    device = tmp_path.stat().st_dev
    with pytest.raises(ValueError, match='verification failed'):
        archive_cold.copy_verified(original, backup, expected='wrong', device=device)
    assert not backup.exists()
    archive_cold.copy_verified(original, backup, expected=checksum, device=device)
    restored = tmp_path / 'restored'
    timestamp = 1600000000123456789
    archive_cold.copy_verified(backup, restored, expected=checksum, device=device, mtime_ns=timestamp)
    assert restored.read_bytes() == original.read_bytes()
    assert os.stat(restored).st_mtime_ns == timestamp
    with pytest.raises(ValueError, match='different content'):
        archive_cold.copy_verified(original, backup, expected='wrong', device=device)
