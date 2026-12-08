import json
from types import SimpleNamespace

import pytest

from bilibili_live_monitor import warehouse_backfill as backfill


def test_bounded_backfill_resumes_after_budget_and_interruption(tmp_path, monkeypatch):
    root = tmp_path / 'sessions'
    entries = [root / key for key in ('a', 'b', 'c')]
    for entry in entries:
        entry.mkdir(parents=True)
        (entry / 'config.json').write_text('{"local_only": true}')
    ordered = sorted(entries, key=lambda entry: backfill.digest(str(entry)))
    warehouse = tmp_path / 'warehouse.db'
    cursor = tmp_path / 'cursor.json'
    monkeypatch.setattr(backfill, '_ReadRun', lambda _stack, path: SimpleNamespace(warehouse_path=path, maps=({}, {}, {})))
    clock = [0]
    calls = []
    fail = set()
    monkeypatch.setattr(backfill.time, 'monotonic', lambda: clock[0])

    def process(entry, *_args, **_kwargs):
        if entry in fail:
            raise RuntimeError('interrupted before a successful page write')
        calls.append(entry)
        clock[0] += 10
        return {'status': 'updated'}

    monkeypatch.setattr(backfill, '_process_single_session', process)

    def run():
        return backfill.backfill_local_pages(warehouse, [root], execute=True, checkpoint=cursor, budget_seconds=10)

    assert run()['progress']['budget_exhausted']
    assert calls == ordered[:1]
    fail.add(ordered[1])
    with pytest.raises(RuntimeError, match='interrupted'):
        run()
    assert json.loads(cursor.read_text())['last'] == backfill.digest(str(ordered[0]))
    fail.clear()
    for _ in range(3):
        run()
    assert calls == [*ordered, ordered[0]]


def test_checkpoint_requires_explicit_write_mode(tmp_path):
    checkpoint = tmp_path / 'cursor.json'
    with pytest.raises(ValueError, match='--execute'):
        backfill.backfill_local_pages(tmp_path / 'warehouse.db', [], checkpoint=checkpoint, budget_seconds=10)
    assert list(tmp_path.iterdir()) == []
