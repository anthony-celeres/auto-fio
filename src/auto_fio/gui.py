"""Desktop interface for running and watching an Auto-FIO benchmark."""

from __future__ import annotations

import tkinter as tk
from pathlib import Path
from queue import Empty, Queue
from shutil import disk_usage
from statistics import median
from subprocess import CalledProcessError
from threading import Event, Thread
from tkinter import filedialog, messagebox, ttk

from .cli import parse_size
from .profiler import (
    _DEFAULT_FILE_SIZE,
    _DEFAULT_SWEEP,
    _DEFAULT_TRIALS,
    ProfileResult,
    _human,
    profile,
)


class BenchmarkStopped(Exception):
    """The user requested a stop between measurements."""


class BenchmarkWindow:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.events = Queue()
        self.stop_requested = Event()
        self.running = False
        self.closing = False

        self.target = tk.StringVar(root)
        self.backend = tk.StringVar(root, "Auto")
        self.file_size = tk.StringVar(root, f"{_DEFAULT_FILE_SIZE // 1024**3}G")
        self.trials = tk.StringVar(root, str(_DEFAULT_TRIALS))
        self.status = tk.StringVar(root, "Choose a folder on the drive you want to benchmark.")
        self.count = tk.StringVar(root, "")
        self.optimal = tk.StringVar(root, "—")
        self.peak = tk.StringVar(root, "—")
        self.progress = tk.IntVar(root, 0)
        self.rates: dict[int, list[float]] = {}

        root.title("Auto-FIO | Storage benchmark")
        root.geometry("900x680")
        root.minsize(700, 540)
        root.protocol("WM_DELETE_WINDOW", self._close)
        self._build_window()

    def _build_window(self) -> None:
        root = self.root
        style = ttk.Style(root)
        style.theme_use("clam")
        background, ink, muted, accent = "#eff3f8", "#14253c", "#4b6078", "#075cb6"
        root.configure(background=background)
        style.configure("Page.TFrame", background=background)
        style.configure("Panel.TFrame", background="white")
        style.configure("Panel.TLabel", background="white", foreground=ink)
        style.configure("Muted.TLabel", background="white", foreground=muted)
        style.configure(
            "Value.TLabel", background="white", foreground=ink, font=("TkDefaultFont", 17, "bold")
        )
        style.configure(
            "Title.TLabel",
            background=background,
            foreground=ink,
            font=("TkDefaultFont", 23, "bold"),
        )
        style.configure("Subtitle.TLabel", background=background, foreground=muted)
        style.configure("Action.TButton", background=accent, foreground="white", padding=(16, 7))
        style.map("Action.TButton", background=[("disabled", "#a5b4c4"), ("active", "#06488e")])
        style.configure(
            "Benchmark.Horizontal.TProgressbar",
            background=accent,
            troughcolor="#dde6f0",
            lightcolor=accent,
            darkcolor=accent,
        )
        style.configure(
            "Treeview", rowheight=24, background="white", fieldbackground="white", foreground=ink
        )
        style.configure("Treeview.Heading", background="#e7edf5", foreground=ink)

        page = ttk.Frame(root, style="Page.TFrame", padding=(22, 16))
        page.pack(fill="both", expand=True)
        page.columnconfigure(0, weight=1)
        page.rowconfigure(4, weight=1)

        header = ttk.Frame(page, style="Page.TFrame")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        ttk.Label(header, text="Auto-FIO", style="Title.TLabel").pack(side="left")
        ttk.Label(header, text="Sequential storage benchmark", style="Subtitle.TLabel").pack(
            side="left", padx=12, pady=(8, 0)
        )

        settings = ttk.Frame(page, style="Panel.TFrame", padding=(14, 10))
        settings.grid(row=1, column=0, sticky="ew", pady=(0, 9))
        settings.columnconfigure(0, weight=1)
        target_row = ttk.Frame(settings, style="Panel.TFrame")
        target_row.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        target_row.columnconfigure(1, weight=1)
        ttk.Label(target_row, text="Target folder", style="Panel.TLabel").grid(row=0, column=0)
        ttk.Entry(target_row, textvariable=self.target, state="readonly").grid(
            row=0, column=1, sticky="ew", padx=10
        )
        browse = ttk.Button(target_row, text="Browse…", command=self._browse)
        browse.grid(row=0, column=2)

        options = ttk.Frame(settings, style="Panel.TFrame")
        options.grid(row=1, column=0, sticky="ew")
        options.columnconfigure(6, weight=1)
        self.settings = [browse]
        for column, (label, variable, values) in enumerate(
            (
                ("Backend", self.backend, ("Auto", "fio", "Python")),
                ("Test file", self.file_size, ("512M", "1G", "2G", "4G", "8G", "16G")),
                ("Trials", self.trials, ("1", "3", str(_DEFAULT_TRIALS), "10")),
            )
        ):
            ttk.Label(options, text=label, style="Panel.TLabel").grid(row=0, column=2 * column)
            field = ttk.Combobox(
                options, textvariable=variable, values=values, width=7, state="readonly"
            )
            field.grid(row=0, column=2 * column + 1, padx=(6, 12))
            self.settings.append(field)

        self.start_button = ttk.Button(
            options,
            text="Start benchmark",
            style="Action.TButton",
            command=self._start,
            state="disabled",
        )
        self.start_button.grid(row=0, column=7, padx=(0, 7))
        self.stop_button = ttk.Button(options, text="Stop", command=self._stop, state="disabled")
        self.stop_button.grid(row=0, column=8)

        summary = ttk.Frame(page, style="Panel.TFrame", padding=(14, 8))
        summary.grid(row=2, column=0, sticky="ew", pady=(0, 9))
        summary.columnconfigure((0, 1), weight=1, uniform="metric")
        for column, (label, value) in enumerate(
            (
                ("Recommended block size", self.optimal),
                ("Peak median throughput", self.peak),
            )
        ):
            ttk.Label(summary, text=label, style="Muted.TLabel").grid(
                row=0, column=column, sticky="w"
            )
            ttk.Label(summary, textvariable=value, style="Value.TLabel").grid(
                row=1, column=column, sticky="w"
            )

        status = ttk.Frame(page, style="Page.TFrame")
        status.grid(row=3, column=0, sticky="ew", pady=(0, 9))
        status.columnconfigure(0, weight=1)
        ttk.Label(status, textvariable=self.status, style="Subtitle.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(status, textvariable=self.count, style="Subtitle.TLabel").grid(
            row=0, column=1, sticky="e"
        )
        self.bar = ttk.Progressbar(
            status,
            variable=self.progress,
            mode="determinate",
            style="Benchmark.Horizontal.TProgressbar",
        )
        self.bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(5, 0))

        results = ttk.Frame(page, style="Panel.TFrame")
        results.grid(row=4, column=0, sticky="nsew")
        results.rowconfigure(0, weight=1)
        results.columnconfigure(0, weight=1)
        self.table = ttk.Treeview(
            results,
            show="headings",
            selectmode="browse",
            columns=("block", "latest", "median", "trials", "result"),
        )
        self.table.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(results, orient="vertical", command=self.table.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.table.configure(yscrollcommand=scroll.set)
        for key, title, width, anchor in (
            ("block", "Block size", 115, "w"),
            ("latest", "Latest (MiB/s)", 155, "e"),
            ("median", "Median (MiB/s)", 155, "e"),
            ("trials", "Trials", 65, "center"),
            ("result", "Result", 145, "w"),
        ):
            self.table.heading(key, text=title, anchor=anchor)
            self.table.column(key, width=width, minwidth=width, anchor=anchor)
        self.table.tag_configure("optimal", background="#d7eff1", foreground="#124e58")
        self.table.tag_configure("peak", background="#e3edfb", foreground="#173f73")
        self.table.tag_configure("alternate", background="#f5f8fc")

    def _browse(self) -> None:
        folder = filedialog.askdirectory(
            parent=self.root, initialdir=self.target.get() or str(Path.home())
        )
        if folder:
            self.target.set(folder)
            self.start_button.state(["!disabled"])
            self.status.set("Ready to benchmark.")

    def _start(self) -> None:
        if self.running:
            return
        folder = self.target.get()
        file_size = parse_size(self.file_size.get())
        trials = int(self.trials.get())
        try:
            if not folder or not Path(folder).is_dir():
                raise ValueError("Choose an available folder on the drive you want to test.")
            if disk_usage(folder).free < file_size:
                raise ValueError(f"The selected drive needs at least {_human(file_size)} free.")
        except (OSError, ValueError) as error:
            messagebox.showerror("Cannot start benchmark", str(error), parent=self.root)
            return

        self.stop_requested.clear()
        self.running = True
        self.optimal.set("—")
        self.peak.set("—")
        self.trial_count = trials
        self.rates = {size: [] for size in _DEFAULT_SWEEP if size <= file_size}
        self.total = len(self.rates) * trials
        self.progress.set(0)
        self.count.set(f"0 / {self.total}")
        self.bar.configure(maximum=self.total)
        self.status.set(f"Preparing a temporary {_human(file_size)} test file…")
        self.table.delete(*self.table.get_children())
        for index, size in enumerate(self.rates):
            self.table.insert(
                "",
                "end",
                iid=str(size),
                values=(_human(size), "—", "—", 0, ""),
                tags=("alternate",) if index % 2 else (),
            )
        for control in (*self.settings, self.start_button):
            control.state(["disabled"])
        self.stop_button.state(["!disabled"])
        worker = Thread(
            target=self._run, args=(folder, file_size, self.backend.get().lower(), trials)
        )
        worker.start()
        self.root.after(80, self._poll)

    def _run(self, folder: str, file_size: int, backend: str, trials: int) -> None:
        def on_measurement(trial: int, size: int, rate: float) -> None:
            if self.stop_requested.is_set():
                raise BenchmarkStopped
            self.events.put(("measurement", (trial, size, rate)))

        try:
            result = profile(
                folder,
                file_size=file_size,
                backend=backend,
                trials=trials,
                on_measurement=on_measurement,
            )
        except BenchmarkStopped:
            self.events.put(("stopped", None))
        except CalledProcessError as error:
            details = error.stderr or error.stdout or ""
            if isinstance(details, bytes):
                details = details.decode(errors="replace")
            message = details.strip()[-1000:] or f"fio exited with code {error.returncode}."
            self.events.put(("error", message))
        except Exception as error:
            self.events.put(("error", str(error) or type(error).__name__))
        else:
            self.events.put(("complete", result))

    def _poll(self) -> None:
        while True:
            try:
                event, value = self.events.get_nowait()
            except Empty:
                self.root.after(80, self._poll)
                return
            if event == "measurement":
                self._measurement(*value)
            else:
                self._finish(event, value)
                return

    def _measurement(self, trial: int, size: int, rate: float) -> None:
        rates = self.rates[size]
        rates.append(rate)
        self.table.item(
            str(size),
            values=(_human(size), f"{rate:,.2f}", f"{median(rates):,.2f}", len(rates), ""),
        )
        done = self.progress.get() + 1
        self.progress.set(done)
        self.count.set(f"{done} / {self.total}")
        if not self.stop_requested.is_set():
            self.status.set(f"Trial {trial} of {self.trial_count} · {_human(size)} read complete")

    def _finish(self, event: str, value: ProfileResult | str | None) -> None:
        self.running = False
        if self.closing:
            self.root.destroy()
            return
        for control in (*self.settings, self.start_button):
            control.state(["!disabled"])
        self.stop_button.state(["disabled"])
        if event == "complete":
            self._show_result(value)
        elif event == "error":
            self.status.set("Benchmark failed.")
            messagebox.showerror("Benchmark failed", value, parent=self.root)
        else:
            self.status.set("Benchmark stopped. The table shows the completed measurements.")

    def _show_result(self, result: ProfileResult) -> None:
        self.optimal.set(_human(result.optimal_block_size))
        self.peak.set(f"{result.peak_throughput_mbps:,.2f} MiB/s")
        for sample in result.samples:
            row = str(sample.block_size)
            labels = []
            if sample.block_size == result.optimal_block_size:
                labels.append("Optimal")
            if sample.throughput_mbps == result.peak_throughput_mbps:
                labels.append("Peak")
            if labels:
                self.table.set(row, "result", " · ".join(labels))
                self.table.item(row, tags=(labels[0].lower(),))
        self.table.see(str(result.optimal_block_size))
        self.status.set(f"Complete · {result.backend} backend · {result.threshold:.0%} of peak")

    def _stop(self) -> None:
        self.stop_requested.set()
        self.stop_button.state(["disabled"])
        self.status.set("Stopping after the current measurement…")

    def _close(self) -> None:
        if self.running:
            self.closing = True
            self._stop()
        else:
            self.root.destroy()


def main() -> None:
    root = tk.Tk()
    BenchmarkWindow(root)
    root.mainloop()


if __name__ == "__main__":
    main()
