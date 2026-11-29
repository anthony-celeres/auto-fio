"""Measurement backends: gold-standard ``fio`` and a portable pure-Python one."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator, Sequence

Measurement = tuple[int, float]  # (block_size_bytes, throughput_mbps)

# macOS fcntl command to disable the unified buffer cache for a descriptor.
_F_NOCACHE = 48


class Backend:
    """Backend interface: measure sequential-read throughput per block size."""

    name = "base"

    def available(self) -> bool:
        return True

    def measure(
        self, path: str, block_sizes: Sequence[int], file_size: int
    ) -> list[Measurement]:
        raise NotImplementedError

    def measure_trials(
        self, path: str, block_sizes: Sequence[int], file_size: int, trials: int
    ) -> list[list[Measurement]]:
        """Run complete sweeps, reusing benchmark setup when supported."""
        sweeps: list[list[Measurement]] = [[] for _ in range(trials)]
        for trial, bs, mbps in self.iter_measurements(path, block_sizes, file_size, trials):
            sweeps[trial - 1].append((bs, mbps))
        return sweeps

    def iter_measurements(
        self, path: str, block_sizes: Sequence[int], file_size: int, trials: int
    ) -> Generator[tuple[int, int, float], None, None]:
        """Yield (1-based trial, block size in bytes, throughput in MiB/s)."""
        for trial in range(1, trials + 1):
            for bs, mbps in self.measure(path, block_sizes, file_size):
                yield trial, bs, mbps


class PythonBackend(Backend):
    """Portable pure-Python sequential-read benchmark.

    Writes a temporary test file on the target filesystem, then reads it back
    at each block size. Cache eviction is *best effort* (``F_NOCACHE`` on macOS,
    ``posix_fadvise(DONTNEED)`` on Linux, none on Windows), so absolute numbers
    can be optimistic where the OS caches the file. Prefer the ``fio`` backend
    (``--direct=1``) when accuracy matters; this backend exists so a result is
    always available and to validate ``fio`` against a second method.
    """

    name = "python"

    def measure(self, path, block_sizes, file_size):
        return self.measure_trials(path, block_sizes, file_size, 1)[0]

    def iter_measurements(self, path, block_sizes, file_size, trials):
        valid_sizes = [bs for bs in block_sizes if bs <= file_size]
        testfile = _make_test_file(path, file_size)
        try:
            for trial in range(1, trials + 1):
                for bs in valid_sizes:
                    nbytes, elapsed = _timed_sequential_read(testfile, bs)
                    mbps = (nbytes / (1024 * 1024)) / elapsed if elapsed > 0 else 0.0
                    yield trial, bs, mbps
        finally:
            try:
                os.remove(testfile)
            except OSError:
                pass


class FioBackend(Backend):
    """Wraps the ``fio`` binary with direct I/O (bypasses the page cache)."""

    name = "fio"

    def available(self) -> bool:
        return shutil.which("fio") is not None

    def measure(self, path, block_sizes, file_size):
        return self.measure_trials(path, block_sizes, file_size, 1)[0]

    def iter_measurements(self, path, block_sizes, file_size, trials):
        target = _target_dir(path)
        with tempfile.TemporaryDirectory(dir=target) as tmp:
            test_file = "autofio_bench.dat"
            valid_sizes = [bs for bs in block_sizes if bs <= file_size]
            if valid_sizes:
                _prepare_fio_file(tmp, test_file, file_size)
            for trial in range(1, trials + 1):
                for bs in valid_sizes:
                    yield trial, bs, _run_fio(tmp, bs, file_size, filename=test_file)


def select_backend(name: str = "auto") -> Backend:
    """Resolve a backend by name (``auto`` prefers fio, falls back to python)."""
    if name == "auto":
        fio = FioBackend()
        return fio if fio.available() else PythonBackend()
    if name == "fio":
        fio = FioBackend()
        if not fio.available():
            raise RuntimeError("fio backend requested but 'fio' is not on PATH")
        return fio
    if name == "python":
        return PythonBackend()
    raise ValueError(f"unknown backend {name!r} (use 'auto', 'fio', or 'python')")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _target_dir(path: str) -> str:
    path = os.path.abspath(path)
    if os.path.isdir(path):
        return path
    return os.path.dirname(path) or "."


def _make_test_file(path: str, size: int) -> str:
    """Create a temp file of *size* bytes on the same filesystem as *path*."""
    fd, name = tempfile.mkstemp(prefix=".autofio_", dir=_target_dir(path))
    try:
        chunk = b"\0" * (1024 * 1024)
        written = 0
        with os.fdopen(fd, "wb") as f:
            while written < size:
                n = min(len(chunk), size - written)
                f.write(chunk[:n])
                written += n
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        try:
            os.remove(name)
        except OSError:
            pass
        raise
    return name


def _advise_no_cache(fd: int) -> None:
    """Best-effort request to not serve reads from the OS page cache."""
    try:
        if sys.platform == "darwin":
            import fcntl

            fcntl.fcntl(fd, _F_NOCACHE, 1)
        elif sys.platform.startswith("linux") and hasattr(os, "posix_fadvise"):
            size = os.fstat(fd).st_size
            os.posix_fadvise(fd, 0, size, os.POSIX_FADV_DONTNEED)
    except (OSError, ValueError, ImportError):
        pass


def _timed_sequential_read(name: str, bs: int) -> tuple[int, float]:
    """Read *name* sequentially in *bs*-byte chunks; return (bytes, seconds)."""
    fd = os.open(name, os.O_RDONLY)
    try:
        _advise_no_cache(fd)
        total = 0
        start = time.perf_counter()
        while True:
            block = os.read(fd, bs)
            if not block:
                break
            total += len(block)
        elapsed = time.perf_counter() - start
    finally:
        os.close(fd)
    return total, elapsed


def _prepare_fio_file(
    directory: str,
    filename: str,
    file_size: int,
) -> None:
    """Pre-allocate and write test file sequentially with direct I/O for speed."""
    fio_bin = shutil.which("fio") or "fio"
    prep_bs = min(4 * 1024 * 1024, file_size)
    cmd = [
        fio_bin,
        "--name=setup",
        "--rw=write",
        f"--bs={prep_bs}",
        f"--size={file_size}",
        "--direct=1",
        "--iodepth=1",
        f"--filename={filename}",
    ]
    if sys.platform == "win32":
        cmd.extend(["--thread", "--ioengine=windowsaio"])
    subprocess.run(
        cmd,
        cwd=directory,
        capture_output=True,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _run_fio(
    path: str,
    bs: int,
    file_size: int,
    filename: str = "autofio_bench.dat",
) -> float:
    """Run a single fio sequential-read job and return throughput in MB/s."""
    directory = path if os.path.isdir(path) else _target_dir(path)
    fio_bin = shutil.which("fio") or "fio"
    cmd = [
        fio_bin,
        "--name=seqread",
        "--rw=read",
        f"--bs={bs}",
        f"--size={file_size}",
        "--direct=1",
        "--iodepth=1",
        f"--filename={filename}",
        "--output-format=json",
    ]
    if sys.platform == "win32":
        cmd.extend(["--thread", "--ioengine=windowsaio"])
    proc = subprocess.run(
        cmd,
        cwd=directory,
        capture_output=True,
        text=True,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    stdout = proc.stdout
    brace = stdout.find("{")
    if brace != -1:
        stdout = stdout[brace:]
    data = json.loads(stdout)
    # fio reports bandwidth in KiB/s.
    bw_kib = data["jobs"][0]["read"]["bw"]
    return bw_kib / 1024.0
