"""Profiling orchestration: sweep block sizes, then pick the knee."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Sequence
from contextlib import closing
from statistics import median

from .backends import select_backend
from .knee import detect_knee

# Default sweep: 512 KiB … 1 GiB, doubling.
_DEFAULT_SWEEP: tuple[int, ...] = tuple(1 << e for e in range(19, 31))
# Default test-file size for both backends.
_DEFAULT_FILE_SIZE: int = 8 * 1024**3  # 8 GiB
_DEFAULT_TRIALS = 5


def _human(n: int) -> str:
    """Render a byte count as a compact binary-unit string."""
    step = 1024.0
    value = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < step or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= step
    return f"{n} B"


@dataclasses.dataclass(frozen=True)
class BlockSample:
    """A single measurement: throughput at one block size."""

    block_size: int
    throughput_mbps: float


@dataclasses.dataclass(frozen=True)
class ProfileResult:
    """The full result of a profiling run."""

    samples: tuple[BlockSample, ...]
    optimal_block_size: int
    peak_throughput_mbps: float
    backend: str
    threshold: float
    trials: int = 1

    def summary(self) -> str:
        """Human-readable report of the sweep and the chosen block size."""
        lines = [
            f"auto-fio · backend={self.backend} · threshold={self.threshold:.0%}"
            f" · trials={self.trials}",
            "",
        ]
        for s in self.samples:
            marker = "  (optimal)" if s.block_size == self.optimal_block_size else ""
            if s.throughput_mbps == self.peak_throughput_mbps:
                marker += "  (peak)"
            lines.append(
                f"  {_human(s.block_size):>10}  {s.throughput_mbps:8.1f} MB/s{marker}"
            )
        lines += [
            "",
            f"Optimal block size: {self.optimal_block_size} bytes "
            f"({_human(self.optimal_block_size)}) — reaches {self.threshold:.0%} "
            f"of the {self.peak_throughput_mbps:.0f} MB/s peak.",
        ]
        return "\n".join(lines)


def profile(
    path: str = ".",
    *,
    block_sizes: Sequence[int] | None = None,
    file_size: int = _DEFAULT_FILE_SIZE,
    backend: str = "auto",
    threshold: float = 0.95,
    trials: int = _DEFAULT_TRIALS,
    on_measurement: Callable[[int, int, float], None] | None = None,
) -> ProfileResult:
    """Profile *path*'s storage and recommend a block size.

    Parameters
    ----------
    path:
        A directory (or file whose directory) on the device to profile.
    block_sizes:
        Block sizes to sweep, in bytes (default: 512 KiB … 1 GiB, doubling).
    file_size:
        Size of the temporary test file in bytes (default: 8 GiB).
    backend:
        ``"auto"`` (fio if available, else python), ``"fio"``, or ``"python"``.
    threshold:
        Fraction of the highest median throughput treated as saturated.
    trials:
        Number of complete sweeps (default: 5). Each block size is scored by
        its median throughput across the sweeps.
    on_measurement:
        Optional callback called after each measurement with the 1-based trial
        number, block size in bytes, and throughput in MiB/s. If it raises an
        exception, the benchmark stops and cleans up its temporary file.
    """
    if not isinstance(trials, int) or trials < 1:
        raise ValueError("trials must be a positive integer")
    sizes = tuple(sorted(set(block_sizes or _DEFAULT_SWEEP)))
    be = select_backend(backend)
    throughputs: dict[int, list[float]] = {}
    with closing(be.iter_measurements(path, sizes, file_size, trials)) as measurements:
        for trial, bs, mbps in measurements:
            throughputs.setdefault(bs, []).append(mbps)
            if on_measurement is not None:
                on_measurement(trial, bs, mbps)
    if not throughputs:
        raise RuntimeError(
            "no measurements produced (all block sizes exceeded the test-file size?)"
        )
    medians = [(bs, median(rates)) for bs, rates in throughputs.items()]
    samples = tuple(BlockSample(bs, mbps) for bs, mbps in medians)
    optimal = detect_knee(medians, threshold)
    peak = max(s.throughput_mbps for s in samples)
    return ProfileResult(samples, optimal, peak, be.name, threshold, trials=trials)


def optimal_block_size(path: str = ".", **kwargs) -> int:
    """Convenience wrapper returning just the recommended block size in bytes."""
    return profile(path, **kwargs).optimal_block_size
