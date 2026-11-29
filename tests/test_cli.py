"""Tests for the command-line interface."""

import json

import pytest

from auto_fio.cli import main, parse_block_sizes, parse_size


@pytest.mark.parametrize(
    "arg, expected",
    [
        ("1024", 1024),
        ("512k", 512 * 1024),
        ("1M", 1024**2),
        ("2MiB", 2 * 1024**2),
        ("32G", 32 * 1024**3),
        ("32GB", 32 * 1024**3),
    ],
)
def test_parse_size(arg, expected):
    assert parse_size(arg) == expected


def test_parse_block_sizes():
    assert parse_block_sizes("2M, 5M, 10M") == [2 * 1024**2, 5 * 1024**2, 10 * 1024**2]
    with pytest.raises(Exception):
        parse_block_sizes("")


def test_cli_table(tmp_path, capsys):
    rc = main([str(tmp_path), "--backend", "python", "--file-size", "2M", "--trials", "1"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "trials=1" in out
    assert "Optimal block size:" in out
    assert "(optimal)" in out
    assert "(peak)" in out


def test_cli_json(tmp_path, capsys):
    rc = main(
        [str(tmp_path), "--backend", "python", "--file-size", str(2 << 20), "--json"]
    )
    assert rc == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["optimal_block_size"] > 0
    assert data["backend"] == "python"
    assert data["trials"] == 5
    assert len(data["samples"]) >= 1
    # Explicit --backend python must not emit the fio nag, and stdout (the JSON)
    # must stay clean regardless.
    assert "fio not found" not in captured.err


def test_cli_suggests_fio_on_auto_fallback(tmp_path, capsys, monkeypatch):
    # Force the auto backend to fall back to python by hiding fio.
    monkeypatch.setattr("auto_fio.backends.FioBackend.available", lambda self: False)
    rc = main(
        [str(tmp_path), "--backend", "auto", "--file-size", str(2 << 20), "--json"]
    )
    assert rc == 0
    captured = capsys.readouterr()
    # Suggestion goes to stderr; stdout stays valid JSON.
    assert "fio not found" in captured.err
    assert json.loads(captured.out)["backend"] == "python"
