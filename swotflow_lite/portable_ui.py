"""Project handoff controls. File and database work runs outside Tk."""
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from swotflow_lite import portable
from swotflow_lite.handoff import PARKED
from swotflow_lite.project import open_project


class TransferControls:
    def __init__(self, app, frame):
        self.app = app
        self.queued = False
        self.export = ttk.Button(frame, text="Export for another computer…", command=self.request_export)
        self.export.pack(side="left", padx=(0, 8))
        app.button(frame, "Import project checkpoint…", self.import_archive)
        self.cancel = ttk.Button(frame, text="Cancel outgoing transfer…", command=self.cancel_export)
        self.refresh()

    def refresh(self, operation=""):
        app = self.app
        self.operation = operation
        parked = app.project and (app.project.root / PARKED).exists()
        available = app.project and not parked and not self.queued and (
            not app.busy or operation in {"Processing", "NASA catalogue planning"})
        self.export.configure(state="normal" if available else "disabled")
        if parked and not app.busy:
            self.cancel.pack(side="left")
        else:
            self.cancel.pack_forget()

    def request_export(self):
        app = self.app
        if app.busy:
            if self.operation == "Processing" and not app.stop.is_set():
                finish = messagebox.askyesnocancel("When should Lite export?",
                    "Yes — finish this batch and its admitted EE tasks, run enabled cleanup, then export.\n\n"
                    "No — stop after the current stage and include retained files and pending task IDs.\n\n"
                    "Cancel — continue the run.", parent=app.root)
                if finish is None:
                    return
            else:
                if not messagebox.askokcancel("Prepare to transfer", "Stop after the current stage and preview the checkpoint?",
                                              parent=app.root):
                    return
                finish = False
            self.queued = True
            if finish:
                app.stop.after_batch.set()
                app.status.set("Transfer requested. Finishing the current batch. Stop after current stage can shorten the wait.")
            else:
                app.stop.set()
                app.status.set("Transfer requested. Waiting for the current stage and upload worker to settle…")
            self.refresh()
            return
        app.launch("Inspecting transfer checkpoint", lambda p: portable.preview(p.root),
                   save=False, on_success=self.choose_archive)

    def finished(self):
        self.refresh()
        if self.queued:
            self.queued = False
            self.app.root.after_idle(self.request_export)

    def choose_archive(self, inventory):
        app = self.app
        if not app.project or app.project.root.resolve() != inventory.root:
            return
        if not messagebox.askokcancel("Export for another computer", inventory.summary() +
                "\n\nAfter export, this copy is paused. Import the ZIP on one computer only. "
                "Pending tasks keep their existing IDs. Sign-in credentials stay on this computer.",
                parent=app.root):
            return
        selected = filedialog.asksaveasfilename(title="Save the checkpoint outside the project",
            parent=app.root, initialfile=app.project.root.name + "-checkpoint.zip",
            defaultextension=".zip", filetypes=[("Lite project checkpoint", "*.zip")])
        if selected:
            app.launch("Exporting project", lambda p: portable.export_project(p.root, Path(selected), app.emit),
                       save=False, on_success=self.exported)

    def exported(self, path):
        self.refresh()
        self.app.status.set(f"Exported {path} ({path.stat().st_size / 2**30:.2f} GiB). This copy is paused for transfer.")

    def cancel_export(self):
        app = self.app
        if messagebox.askyesno("Cancel outgoing transfer",
                "Only cancel if the checkpoint has never been imported. Discard all copies of the unused ZIP. "
                "Enable processing again on this computer?", parent=app.root):
            app.launch("Cancelling outgoing transfer", lambda p: portable.cancel_export(p.root), save=False,
                       on_success=lambda _: app.status.set("Transfer cancelled. You can resume here."))

    def import_archive(self):
        app = self.app
        archive = filedialog.askopenfilename(parent=app.root, title="Select your exported Lite checkpoint",
                                             filetypes=[("Lite project checkpoint", "*.zip")])
        if not archive:
            return
        folder = filedialog.askdirectory(parent=app.root, title="Choose a new or empty project folder on this computer")
        if folder:
            app.launch("Importing project", lambda _: portable.import_project(Path(archive), Path(folder), progress=app.emit),
                       save=False, needs_project=False, on_success=self.imported)

    def imported(self, folder):
        app = self.app
        app.apply(open_project(folder))
        gdal = "" if app.project.config["gdal"]["python"] else " Select your local GDAL Python in Project."
        app.status.set("Project imported." + gdal + " Check Google access, authenticate NASA as needed and select Start / Resume.")
