from __future__ import annotations

import memory_sync


def test_demo_runs_end_to_end(capsys):
    assert memory_sync.main(["demo"]) == 0
    out = capsys.readouterr().out
    assert "2 added" in out
    assert "2 unchanged" in out          # the second sync does no work
    assert "Alice manages auth team" in out


def test_demo_accepts_a_query(capsys):
    assert memory_sync.main(["demo", "what owns the sessions service?"]) == 0
    assert "sessions service" in capsys.readouterr().out


def test_unknown_command_exits_nonzero():
    try:
        memory_sync.main(["nonsense"])
    except SystemExit as exit_code:
        assert exit_code.code != 0
    else:  # pragma: no cover
        raise AssertionError("expected SystemExit")
