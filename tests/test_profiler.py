"""Tests for profiling orchestration and the pure-Python backend.

Uses tiny test files so the suite stays fast and runs on every OS in CI.
"""

import pytest

import auto_fio
from auto_fio.backends import select_backend
from auto_fio.profiler import _human


def test_python_backend_profiles(tmp_path):
    res = auto_fio.profile(
        str(tmp_path),
        block_sizes=[1 << 16, 1 << 18, 1 << 20],
        file_size=4 << 20,  # 4 MiB
        backend="python",
        threshold=0.9,
    )
    assert res.backend == "python"
    assert len(res.samples) == 3
    assert res.optimal_block_size in {1 << 16, 1 << 18, 1 << 20}
    assert res.peak_throughput_mbps > 0


def test_profile_uses_five_trials_and_median(tmp_path, monkeypatch):
    mib = 1024**2
    calls = []
    first_block_rates = iter([80, 96, 97, 98, 10])

    def fake_read(filename, block_size):
        calls.append((filename, block_size))
        rate = next(first_block_rates) if block_size == mib else 100
        return 2 * mib, 2 / rate

    monkeypatch.setattr("auto_fio.backends._timed_sequential_read", fake_read)
    result = auto_fio.profile(
        str(tmp_path), block_sizes=[mib, 2 * mib], file_size=2 * mib, backend="python"
    )

    assert result.trials == 5
    assert [size for _, size in calls] == [mib, 2 * mib] * 5
    assert len({filename for filename, _ in calls}) == 1
    assert [sample.throughput_mbps for sample in result.samples] == pytest.approx([96, 100])
    assert result.optimal_block_size == mib
    assert list(tmp_path.iterdir()) == []


def test_optimal_block_size_returns_positive_int(tmp_path):
    bs = auto_fio.optimal_block_size(
        str(tmp_path),
        block_sizes=[1 << 16, 1 << 18],
        file_size=2 << 20,
        backend="python",
    )
    assert isinstance(bs, int) and bs > 0


def test_block_sizes_larger_than_file_are_skipped(tmp_path):
    res = auto_fio.profile(
        str(tmp_path),
        block_sizes=[1 << 16, 1 << 30],  # second exceeds the 1 MiB test file
        file_size=1 << 20,
        backend="python",
    )
    assert [s.block_size for s in res.samples] == [1 << 16]


def test_all_block_sizes_too_large_raises(tmp_path):
    with pytest.raises(RuntimeError, match="no measurements"):
        auto_fio.profile(
            str(tmp_path),
            block_sizes=[1 << 30],
            file_size=1 << 20,
            backend="python",
        )


def test_no_temp_file_left_behind(tmp_path):
    auto_fio.profile(
        str(tmp_path), block_sizes=[1 << 16], file_size=1 << 20, backend="python"
    )
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".autofio_")]
    assert leftovers == []


def test_measurement_callback_can_stop_and_clean_up(tmp_path):
    measurements = []

    def stop_after_first(trial, block_size, rate):
        measurements.append((trial, block_size))
        assert rate > 0
        raise RuntimeError("stop requested")

    with pytest.raises(RuntimeError, match="stop requested"):
        auto_fio.profile(
            str(tmp_path), block_sizes=[1 << 19, 1 << 20], file_size=1 << 20,
            backend="python", on_measurement=stop_after_first,
        )

    assert measurements == [(1, 1 << 19)]
    assert list(tmp_path.iterdir()) == []


def test_select_backend():
    from auto_fio.backends import Backend

    assert select_backend("python").name == "python"
    # "auto" falls back to the python backend when fio is absent; regardless,
    # it always returns a Backend instance.
    assert isinstance(select_backend("auto"), Backend)


def test_unknown_backend_raises():
    with pytest.raises(ValueError, match="unknown backend"):
        select_backend("magic")


def test_fio_backend_requires_binary(monkeypatch):
    import auto_fio.backends as backends

    monkeypatch.setattr(backends.shutil, "which", lambda _: None)
    with pytest.raises(RuntimeError, match="not on PATH"):
        select_backend("fio")


def test_fio_backend_measure_and_json_parsing(monkeypatch, tmp_path):
    import subprocess

    import auto_fio.backends as backends

    calls = []

    def fake_run(cmd, cwd=None, capture_output=True, text=True, check=True, creationflags=0):
        calls.append((cmd, cwd))
        # Simulate fio on Windows with a mutex warning before JSON payload
        raw_output = (
            "fio: this platform does not support process shared mutexes...\n"
            '{"jobs": [{"read": {"bw": 1048576}}]}'
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=raw_output, stderr="")

    monkeypatch.setattr(backends.shutil, "which", lambda _: "/mock/fio")
    monkeypatch.setattr(subprocess, "run", fake_run)

    fio = backends.FioBackend()
    res = fio.measure(str(tmp_path), [512 * 1024, 1024 * 1024], 2 * 1024 * 1024)

    assert len(res) == 2
    assert res[0] == (512 * 1024, 1024.0)
    assert res[1] == (1024 * 1024, 1024.0)
    # Check that setup prep and read invocations executed in the same temporary directory
    assert len(calls) == 3
    assert "--name=setup" in calls[0][0]
    assert "--name=seqread" in calls[1][0]
    assert calls[0][1] == calls[1][1] == calls[2][1]
    assert "--filename=autofio_bench.dat" in calls[0][0]

    calls.clear()
    sweeps = fio.measure_trials(str(tmp_path), [512 * 1024, 1024 * 1024], 2 * 1024 * 1024, 5)
    assert sweeps == [res] * 5
    assert len(calls) == 11
    assert sum("--name=setup" in cmd for cmd, _ in calls) == 1
    assert len({cwd for _, cwd in calls}) == 1


@pytest.mark.parametrize(
    "n, expected",
    [(512, "512 B"), (1 << 20, "1.0 MiB"), (7 << 20, "7.0 MiB")],
)
def test_human_readable(n, expected):
    assert _human(n) == expected
