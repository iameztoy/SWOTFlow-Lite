"""Settings-only templates are independent of project checkpoint transfers."""
from copy import deepcopy
import os
from pathlib import Path, PureWindowsPath
import sqlite3
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

from swotflow_lite import settings_template as templates
from swotflow_lite.grouping import HEMISPHERE


def _suggest_gdal(saved: str) -> str:
    """A settings file from another platform must use a local interpreter."""
    windows_path = bool(PureWindowsPath(saved).drive) or "\\" in saved or saved.lower().endswith(".exe")
    if (os.name != "nt" and windows_path) or (os.name == "nt" and saved.startswith("/")):
        from swotflow_lite.portable import local_gdal
        return local_gdal()
    return saved


class SettingsControls:
    def __init__(self, app, parent):
        self.app = app
        row = ttk.Frame(parent)
        row.pack(anchor="w", pady=(6, 0))
        app.button(row, "Export settings…", self.export_settings)
        app.button(row, "Import settings…", self.import_settings)
        ttk.Label(row, text="Reuse choices in a new project. Files and history stay here.").pack(side="left")

    def export_settings(self):
        app = self.app
        if app.busy:
            return
        if not app.project:
            messagebox.showinfo("Export settings", "Open the project whose settings you want to reuse.", parent=app.root)
            return
        try:
            document = templates.snapshot(app.project, app.settings_from_controls(for_template=True))
            path = filedialog.asksaveasfilename(parent=app.root, title="Export current settings without project history",
                initialdir=str(app.project.root.parent),
                initialfile=app.project.root.name + ".swotsettings.json", defaultextension=".json",
                filetypes=[("SWOTFlow settings", "*.json")])
            if not path:
                return
            templates.export(Path(path), document)
            app.status.set(f"Settings exported to {path}. The file includes paths and Cloud IDs. "
                           "Your project and sign-ins are unchanged.")
        except (ValueError, KeyError, OSError, RuntimeError) as exc:
            messagebox.showerror("Export settings", str(exc), parent=app.root)

    def import_settings(self):
        app = self.app
        if app.busy:
            return
        path = filedialog.askopenfilename(parent=app.root, title="Import settings into a new project",
                                          filetypes=[("SWOTFlow settings", "*.json")])
        if not path:
            return
        try:
            document = templates.read(Path(path))
            preview = ImportPreview(app, document)
            if preview.result is None:
                return
            app.apply(preview.result)
            app.notebook.select(app.project_page)
            app.status.set("Settings imported into a fresh project. Check GDAL and the Cloud destination, "
                           "then run Catalogue / plan. No downloads or uploads have started.")
        except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
            messagebox.showerror("Import settings", str(exc), parent=app.root)


class ImportPreview(simpledialog.Dialog):
    def __init__(self, app, document):
        self.app = app
        self.document = document
        self.folder = None
        if templates.can_use_open_project(app.project, document):
            self.folder = app.project.root
        super().__init__(app.root, "Import settings into a new project")

    def body(self, master):
        data = self.document["settings"]
        d, lite, cloud = data["download"], data["lite"], data["cloud_upload"]
        pane = ttk.Frame(master, padding=(12, 8))
        pane.pack(fill="both", expand=True)
        pane.columnconfigure(1, weight=1)
        ttk.Label(pane, text="Start with the same settings", font=("Segoe UI", 13, "bold")).grid(
            row=0, column=0, columnspan=3, sticky="w")
        def line(row, title, value):
            ttk.Label(pane, text=title).grid(row=row, column=0, padx=(0, 15), pady=4, sticky="nw")
            ttk.Label(pane, text=value, wraplength=480).grid(row=row, column=1, columnspan=2, sticky="w")
        line(1, "Original folder", self.document["source_folder"])
        line(2, "Acquisitions", f"{len(d['utm_tiles'])} tiles  ·  {d['start_date'] or 'unset'} to {d['end_date'] or 'unset'}")
        grouping = "Zone and hemisphere" if data["mosaic"]["grouping_mode"] == HEMISPHERE else "Tile by tile"
        workflow = "Fully automatic" if lite["mode"] == "automatic" else "Prepare locally"
        line(3, "Processing", f"{workflow}  ·  {grouping}  ·  {data['mosaic']['compression'].upper()}")
        line(4, "Cloud project", cloud["project"] or "Not configured")
        staging = f"gs://{cloud['bucket']}/{cloud['prefix']}  ·  {cloud['staging_limit_gib']:g} GiB limit"
        line(5, "Staging", staging if cloud["bucket"] else "Not configured")
        ttk.Separator(pane).grid(row=6, column=0, columnspan=3, sticky="ew", pady=9)
        self.target = tk.StringVar(self, str(self.folder or "Choose an empty folder…"))
        self.gdal = tk.StringVar(self, _suggest_gdal(data["gdal"]["python"]))
        self.collection = tk.StringVar(self, data["destination_parent"])
        for row, title, value in ((7, "New project", self.target), (8, "GDAL Python", self.gdal),
                                  (9, "EE collection", self.collection)):
            ttk.Label(pane, text=title).grid(row=row, column=0, sticky="w", pady=5)
            entry = ttk.Entry(pane, textvariable=value, width=52, state="readonly" if row == 7 else "normal")
            entry.grid(row=row, column=1, columnspan=2 if row == 9 else 1, sticky="ew")
            # Keep the distinguishing folder or asset name visible on narrow screens.
            entry.after_idle(entry.xview_moveto, 1)
            if row == 7:
                self.folder_entry = entry
            if row != 9:
                ttk.Button(pane, text="Browse…", command=self.choose_folder if row == 7 else self.choose_python).grid(
                    row=row, column=2, padx=(6, 0))
        self.start = tk.BooleanVar(self, lite["start_after_plan"])
        ttk.Checkbutton(pane, text="Start automatically after a successful Catalogue / plan",
                        variable=self.start).grid(row=10, column=0, columnspan=3, sticky="w", pady=(9, 3))
        ttk.Label(pane, wraplength=600, text=(
            "Use a trusted GDAL Python on this computer and an empty collection for a new run. "
            "Project folders, history and Statistics start fresh. This import only saves settings. "
            "To continue an existing run, use Open project or Import project checkpoint.")).grid(
                row=11, column=0, columnspan=3, sticky="w", pady=4)

    def buttonbox(self):
        buttons = ttk.Frame(self, padding=(12, 0, 12, 12))
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Cancel", command=self.cancel).pack(side="right")
        ttk.Button(buttons, text="Import settings", command=self.ok).pack(side="right", padx=8)
        self.bind("<Escape>", self.cancel)

    def choose_folder(self):
        path = filedialog.askdirectory(parent=self, title="Choose a new, empty project folder")
        if path:
            self.folder = Path(path)
            self.target.set(path)
            self.folder_entry.xview_moveto(1)

    def choose_python(self):
        path = filedialog.askopenfilename(parent=self, title="Choose the local GDAL Python executable")
        if path:
            self.gdal.set(path)

    def validate(self):
        if not self.folder:
            self.choose_folder()
        if not self.folder:
            return False
        data = deepcopy(self.document)
        data["settings"]["destination_parent"] = self.collection.get().strip()
        data["settings"]["lite"]["start_after_plan"] = self.start.get()
        try:
            self.result = templates.import_settings(data, self.folder, current=self.app.project,
                                                    gdal=self.gdal.get().strip())
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            messagebox.showerror("Import settings", str(exc), parent=self)
            return False
        return True
