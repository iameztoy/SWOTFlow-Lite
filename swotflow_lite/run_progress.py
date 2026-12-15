"""Shared run progress display across the Lite tabs."""
from __future__ import annotations

import re
import time
import tkinter as tk
from tkinter import ttk

from swotflow_lite.progress_data import Progress


def duration(seconds: float) -> str:
    minutes, seconds = divmod(int(max(0, seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    return f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"


class RunProgressPanel(ttk.Frame):
    """One shared footer across tabs. Only the Tk main thread updates widgets."""
    def __init__(self, parent):
        super().__init__(parent)
        self.columnconfigure(0, weight=1)
        self.stage_bar = ttk.Progressbar(self, length=145)
        self.summary = tk.StringVar()
        self.detail = tk.StringVar()
        self.bar = ttk.Progressbar(self, maximum=100)
        ttk.Label(self, textvariable=self.summary, wraplength=850).grid(row=0, column=0, columnspan=2, sticky="w")
        self.bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=2)
        ttk.Label(self, textvariable=self.detail, wraplength=650).grid(row=2, column=0, sticky="w")
        self.timer = None
        self.active = False
        self.last: Progress | None = None
        self.batch = ""

    def start(self, label: str) -> None:
        self.finish()
        self.active = True
        self.started = time.monotonic()
        self.last = None
        self.batch = ""
        self.operation = label
        self.detail.set("")
        self.bar.configure(mode="indeterminate")
        self.stage_bar.grid_remove()
        self.bar.start(80)
        self.tick()

    def update_work(self, item: Progress) -> None:
        if not self.active:
            return
        if self.last is None or item.label != self.last.label:
            self.batch = ""
            self.detail.set("")
        self.last = item
        self.bar.stop()
        self.bar.configure(mode="determinate", maximum=max(1, item.total), value=item.done)
        if item.detail:
            self.stage_bar.grid_remove()
            self.batch = item.detail
            self.detail.set(item.detail)
        self.render()

    def activity(self, message: str) -> None:
        if not self.active:
            return
        stage = re.match(r"^[^ /\n]+ / ([a-z_]+): (?:\[(\d+/\d+)\] )?([^\n]*)", message)
        if stage:
            name, units, description = stage.groups()
            name = name.replace("_", " ").capitalize()
            transfer = re.match(r"Cloud transfer (\d+(?:\.\d+)?)%:\s*(.*)", description) if name == "Upload" else None
            line = name
            if units:
                done, total = (int(n) for n in units.split("/"))
                self.stage_bar.configure(maximum=max(total, 1), value=min(done, total))
                self.stage_bar.grid(row=2, column=1, sticky="e", padx=(8, 0))
                line = f"{name} {units}"
            elif transfer:
                pct, asset = transfer.groups()
                self.stage_bar.configure(maximum=100, value=min(float(pct), 100))
                self.stage_bar.grid(row=2, column=1, sticky="e", padx=(8, 0))
                line = f"File transfer {pct}%"
                description = asset.rsplit("/", 1)[-1]
            else:
                self.stage_bar.grid_remove()
            description = description.replace("\t", " ")[:100]
            self.detail.set(" · ".join(v for v in (self.batch, line, description) if v))
        elif message.startswith(("Waiting for ", "Retrying NASA", "Local storage limit:", "Batch retained for review:")):
            self.stage_bar.grid_remove()
            self.detail.set(message)

    def render(self) -> None:
        elapsed = duration(time.monotonic() - self.started)
        text = self.operation
        if self.last:
            item = self.last
            pct = 100 * item.done // item.total if item.total else 0
            text = f"{item.label}  {item.done}/{item.total} ({pct}%)" if item.total else f"{item.label}  0 planned"
        text += f"   ·   Elapsed {elapsed}"
        if self.active and self.last and self.last.done < self.last.total:
            if self.last.remaining is not None:
                text += f"   ·   Estimated remaining at last checkpoint ~{duration(self.last.remaining)}"
            else:
                text += "   ·   Waiting for timing data"
        self.summary.set(text)

    def tick(self) -> None:
        self.render()
        self.timer = self.after(1000, self.tick)

    def finish(self) -> None:
        if self.timer is not None:
            self.after_cancel(self.timer)
            self.timer = None
        if self.active:
            self.active = False
            self.stage_bar.grid_remove()
            if not self.last:
                self.bar.stop()
                self.bar.configure(mode="determinate", value=0, maximum=100)
            self.render()

    def clear(self) -> None:
        self.finish()
        self.last = None
        self.summary.set("")
        self.detail.set("")
        self.bar.configure(mode="determinate", value=0, maximum=100)
