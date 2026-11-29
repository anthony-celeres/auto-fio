"""Command-line entry point: ``auto-fio`` / ``python -m auto_fio``."""

from __future__ import annotations

import argparse
import json
import re
import sys

from .hints import fio_missing_warning
from .profiler import _DEFAULT_FILE_SIZE, _DEFAULT_TRIALS, profile


def parse_size(val: str) -> int:
    """Parse size strings like '32G', '32GB', '1024M', or raw integer bytes."""
    val = val.strip()
    units = {
        "k": 1024,
        "kb": 1024,
        "kib": 1024,
        "m": 1024**2,
        "mb": 1024**2,
        "mib": 1024**2,
        "g": 1024**3,
        "gb": 1024**3,
        "gib": 1024**3,
        "t": 1024**4,
        "tb": 1024**4,
        "tib": 1024**4,
    }
    match = re.match(r"^(\d+(?:\.\d+)?)\s*([a-zA-Z]*)$", val)
    if not match:
        raise argparse.ArgumentTypeError(f"invalid size: {val!r}")
    num_str, unit_str = match.groups()
    num = float(num_str)
    if not unit_str:
        return int(num)
    unit_lower = unit_str.lower()
    if unit_lower in units:
        return int(num * units[unit_lower])
    raise argparse.ArgumentTypeError(f"unknown size unit: {unit_str!r}")


def parse_block_sizes(val: str) -> list[int]:
    """Parse comma-separated block sizes like '2M,5M,10M,25M'."""
    parts = [p.strip() for p in val.split(",") if p.strip()]
    if not parts:
        raise argparse.ArgumentTypeError("block sizes list cannot be empty")
    return [parse_size(p) for p in parts]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="auto-fio",
        description="Automated Flexible I/O tester — recommend an optimal I/O "
        "block size for your storage device.",
    )
    parser.add_argument(
        "path",
        nargs="?",
        default=".",
        help="directory (or file) on the device to profile (default: cwd)",
    )
    parser.add_argument(
        "--backend",
        choices=["auto", "fio", "python"],
        default="auto",
        help="measurement backend (default: auto — fio if available, else python)",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=0.95,
        help="fraction of peak throughput that counts as saturated (default: 0.95)",
    )
    parser.add_argument(
        "--file-size",
        type=parse_size,
        default=_DEFAULT_FILE_SIZE,
        help="test-file size in bytes (e.g. 8G, 32GB, 512M; default: 8 GiB)",
    )
    parser.add_argument(
        "--block-sizes",
        type=parse_block_sizes,
        default=None,
        help="comma-separated block sizes to sweep (default: 512 KiB to 1 GiB, doubling)",
    )
    parser.add_argument(
        "--trials",
        type=int,
        default=_DEFAULT_TRIALS,
        help="number of sweeps to combine by median throughput (default: %(default)s)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON instead of a table",
    )
    args = parser.parse_args(argv)
    if args.trials < 1:
        parser.error("--trials must be a positive integer")

    result = profile(
        args.path,
        block_sizes=args.block_sizes,
        file_size=args.file_size,
        backend=args.backend,
        threshold=args.threshold,
        trials=args.trials,
    )

    # Nudge toward the gold-standard backend if we silently fell back off fio.
    # Always to stderr so machine-readable stdout (--json) stays clean.
    warning = fio_missing_warning(args.backend, result.backend)
    if warning is not None:
        print(warning, file=sys.stderr)

    if args.json:
        print(
            json.dumps(
                {
                    "optimal_block_size": result.optimal_block_size,
                    "peak_throughput_mbps": round(result.peak_throughput_mbps, 2),
                    "backend": result.backend,
                    "threshold": result.threshold,
                    "trials": result.trials,
                    "samples": [
                        {
                            "block_size": s.block_size,
                            "throughput_mbps": round(s.throughput_mbps, 2),
                        }
                        for s in result.samples
                    ],
                },
                indent=2,
            )
        )
    else:
        print(result.summary())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
