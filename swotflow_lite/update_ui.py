"""User-initiated release checks and installation on an idle Lite session."""
from __future__ import annotations

from queue import Empty, Queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk

from swotflow_lite import __version__, app_update, update_boot as boot


class UpdateDialog(tk.Toplevel):
    def __init__(self, owner):
        super().__init__(owner.root)
        self.owner = owner
        self.title("SWOTFlow Lite updates")
        self.transient(owner.root)
        self.resizable(False, False)
        self.grab_set()
        self.events = Queue()
        self.installing = False
        self.release = None
        self.timer = None
        self.protocol("WM_DELETE_WINDOW", self.dismiss)
        frame = ttk.Frame(self, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=f"Installed version   {__version__}", font=("Segoe UI", 11, "bold")).pack(anchor="w")
        self.status = tk.StringVar(value="Checking the official Lite releases on GitHub…")
        ttk.Label(frame, textvariable=self.status, width=58, wraplength=410).pack(anchor="w", pady=12)
        actions = ttk.Frame(frame)
        actions.pack(fill="x")
        self.action = ttk.Button(actions)
        self.close_button = ttk.Button(actions, text="Close", command=self.dismiss)
        self.close_button.pack(side="right")
        root = boot.installation_root()
        store = boot.update_store(root)
        selected = boot.active_slot(root, store, boot.read_selection(store).get("selected"))
        if selected and boot.version_key(boot.source_version(selected / "app")) > boot.version_key(__version__):
            self.ready(boot.source_version(selected / "app"))
        else:
            self.work("release", app_update.latest_release)

    def work(self, event, task):
        def background():
            try:
                self.events.put((event, task()))
            except Exception as exc:
                self.events.put(("error", str(exc)))
        threading.Thread(target=background, daemon=True, name="lite-application-update").start()
        self.timer = self.after(125, self.drain)

    def drain(self):
        self.timer = None
        try:
            while True:
                kind, result = self.events.get_nowait()
                if kind == "progress":
                    self.status.set(result)
                    continue
                self.installing = False
                self.close_button.configure(state="normal")
                if kind == "error":
                    self.status.set("Update check or installation failed.\n\n" + result)
                elif kind == "installed":
                    self.ready(self.release.version)
                elif boot.version_key(result.version) > boot.version_key(__version__):
                    self.release = result
                    self.status.set(f"Version {result.version} is available on GitHub. Lite will verify it and "
                                    "prepare it for restart. If its Python requirements change, additional packages "
                                    "may download into a separate environment.")
                    self.action.configure(text=f"Install v{result.version}", command=self.install)
                    self.action.pack(side="left")
                else:
                    self.status.set(f"Latest published release   {result.version}\nYour installation is up to date.")
                return
        except Empty:
            self.timer = self.after(125, self.drain)

    def install(self):
        if self.installing or self.owner.busy:
            return
        self.installing = True
        self.close_button.configure(state="disabled")
        self.action.pack_forget()
        self.work("installed", lambda: app_update.install(
            boot.installation_root(), __version__, self.release,
            lambda message: self.events.put(("progress", message))))

    def ready(self, version):
        self.status.set(f"Version {version} is ready. Restart Lite now or close this dialog and use it on your next launch.")
        self.action.configure(text="Restart Lite", command=self.restart)
        self.action.pack(side="left")

    def restart(self):
        if self.owner.busy or self.owner.stats_busy:
            self.status.set("Wait for the current operation or Statistics refresh to finish, then choose Restart Lite.")
            return
        if self.owner.project is not None:
            save = messagebox.askyesnocancel("Restart Lite", "Save the current project settings before restarting?",
                                             parent=self)
            if save is None or (save and not self.owner.save()):
                return
        self.owner.restart_for_update = True
        self.dismiss()
        self.owner.root.destroy()

    def dismiss(self):
        if self.installing:
            return
        if self.timer is not None:
            self.after_cancel(self.timer)
        self.owner.update_dialog = None
        self.destroy()
