"""Small desktop interface over the verified processing and Cloud engines."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
from queue import Queue, Empty
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import webbrowser

from swotflow.earthengine.cloud.config import CloudConfig, project_id_error
from swotflow.core.power import macos_activity
from swotflow.paths import APP_ROOT
from swotflow.project.model import save_project
from swotflow.processing.download import normalize_utm_tiles
from swotflow.processing.encoding import COMPRESSION_LABELS, COMPRESSION_LABEL_BY_VALUE
from swotflow_lite import __version__
from swotflow_lite import project as model, planner, runner, statistics
from swotflow_lite.tile_selection import ContinentPicker, TileMapDialog, combine_continents
from swotflow_lite.statistics_ui import StatisticsPanel
from swotflow_lite.statistics_details import requested_scope, nasa_search_details, export_statistics
from swotflow_lite.grouping import LABELS, EXACT, HEMISPHERE, WINDOWS
from swotflow_lite.zone_ui import ZonePanel
from swotflow_lite.run_progress import RunProgressPanel


def _mac_scroll(event):
    """Aqua reports small trackpad deltas over the form's child widgets."""
    widget = event.widget
    while widget is not None:
        if isinstance(widget, (tk.Text, tk.Listbox, ttk.Treeview, ttk.Combobox)):
            return
        if isinstance(widget, tk.Canvas):
            if getattr(widget, "_scroll_form", False):
                widget.yview_scroll(max(-10, min(10, -event.delta)), "units")
            return
        widget = getattr(widget, "master", None)


class LiteApp:
    """Keep GUI mutation on the main thread and one project operation at a time."""
    def __init__(self, root: tk.Tk, *, auto_statistics: bool=True) -> None:
        self.root=root; self.project=None; self.busy=False
        aqua = root.tk.call("tk", "windowingsystem") == "aqua"
        if aqua:
            root.createcommand("tk::mac::Quit", self.close)
            root.bind("<MouseWheel>", _mac_scroll, add="+")
        self.auto_statistics=auto_statistics;self.stats_busy=False;self.stats_pending=False
        self.stats_started=0.0;self.stats_interval=60.0
        self.stats_generation=0;self.stats_last=0.0;self.active_project=None
        from swotflow_lite.handoff import TransferStop
        self.events=Queue(); self.stop=TransferStop(); self.buttons=[]
        root.title(f"SWOTFlow v{__version__}"); root.geometry("1120x820")
        self.title=tk.StringVar(value=f"SWOTFlow v{__version__}")
        header = ttk.Frame(root)
        header.pack(fill="x", padx=14, pady=10)
        ttk.Label(header,textvariable=self.title,font=("Segoe UI",12,"bold")).pack(side="left")
        self.update_dialog = None
        self.restart_for_update = False
        update_button = ttk.Button(header, text="Check for updates…", command=self.check_for_updates)
        update_button.pack(side="right")
        self.buttons.append(update_button)
        self.notebook=ttk.Notebook(root); self.notebook.pack(fill="both",expand=True,padx=12)
        self.tabs={}
        for name in ("Project", "Process", "Cloud", "Statistics"):
            outer=ttk.Frame(self.notebook); self.notebook.add(outer,text=name)
            if name=="Project":
                self.project_page=outer
            if name=="Statistics":
                frame=ttk.Frame(outer,padding=12);frame.pack(fill="both",expand=True)
                self.tabs[name]=frame;continue
            if name == "Cloud":
                self.cloud_page = outer
            if name == "Process":
                self.process_actions = ttk.Frame(outer, padding=(12, 6))
                self.process_actions.pack(side="bottom", fill="x")
            canvas=tk.Canvas(outer,highlightthickness=0); bar=ttk.Scrollbar(outer,orient="vertical",command=canvas.yview)
            canvas.configure(yscrollcommand=bar.set); bar.pack(side="right",fill="y"); canvas.pack(fill="both",expand=True)
            frame=ttk.Frame(canvas,padding=14); window=canvas.create_window((0,0),window=frame,anchor="nw")
            frame.bind("<Configure>",lambda e,c=canvas:c.configure(scrollregion=c.bbox("all")))
            canvas.bind("<Configure>",lambda e,c=canvas,w=window:c.itemconfigure(w,width=e.width))
            if aqua:
                canvas._scroll_form = True
                canvas.configure(yscrollincrement=6)
            else:
                canvas.bind("<MouseWheel>",lambda e,c=canvas:c.yview_scroll(int(-e.delta/120),"units"))
            frame.columnconfigure(1,weight=1); self.tabs[name]=frame
        self.vars={}
        self._project_tab(); self._process_tab(); self._cloud_tab(); self._statistics_tab()
        from swotflow_lite.home import Home
        self.home = Home(self)
        self.notebook.insert(0, self.home, text="Home")
        self.notebook.select(self.home)
        self.status=tk.StringVar(value="Ready. No project data is stored in the application folder.")
        ttk.Label(root,textvariable=self.status,wraplength=1080).pack(fill="x",padx=12,pady=5)
        self.run_progress = RunProgressPanel(root)
        self.log=tk.Text(root,height=9,wrap="word",state="disabled"); self.log.pack(fill="both",padx=12,pady=(0,8))
        root.protocol("WM_DELETE_WINDOW",self.close); root.after(150,self.drain)
        self.notebook.bind("<<NotebookTabChanged>>",self.statistics_selected)
        if auto_statistics:root.after(30000,self.poll_statistics)

    def entry(self, tab: str | ttk.Frame, row: int, key: str, label: str, value: str="") -> ttk.Entry:
        """Add an editable setting with a shared variable."""
        frame=self.tabs[tab] if isinstance(tab, str) else tab
        self.vars[key]=tk.StringVar(value=value)
        ttk.Label(frame,text=label).grid(row=row,column=0,sticky="w",pady=5,padx=(0,16))
        field = ttk.Entry(frame, textvariable=self.vars[key])
        field.grid(row=row, column=1, sticky="ew", pady=5)
        return field

    def button(self, parent: object, text: str, command: object) -> None:
        """Register operation buttons so overlapping runs are disabled."""
        b=ttk.Button(parent,text=text,command=command); b.pack(side="left",padx=(0,8));self.buttons.append(b)

    def _project_tab(self) -> None:
        """Set the project scope and its native mosaic grouping."""
        f = self.tabs["Project"]
        project_buttons = ttk.Frame(f)
        project_buttons.grid(row=0, column=0, columnspan=2, sticky="w", pady=6)
        actions = ttk.Frame(project_buttons)
        actions.pack(anchor="w")
        self.button(actions,"New project",self.new); self.button(actions,"Open project",self.open)
        self.button(actions,"Save settings",self.save)
        from swotflow_lite.settings_ui import SettingsControls
        self.settings_files = SettingsControls(self, project_buttons)
        from swotflow_lite.portable_ui import TransferControls
        transfers = ttk.Frame(project_buttons)
        transfers.pack(anchor="w", pady=(5, 0))
        self.transfer = TransferControls(self, transfers)
        self.entry("Project",1,"tiles","UTM tiles (comma separated)","UTM35L")
        tools=ttk.Frame(f); tools.grid(row=2,column=0,columnspan=2,sticky="w",pady=6)
        self.button(tools,"Select on map…",self.select_map)
        self.button(tools,"Clear tiles",lambda:self.set_tiles([]))
        self.tile_count=tk.StringVar(value="1 tile selected")
        ttk.Label(tools,textvariable=self.tile_count).pack(side="left")
        self.vars["tiles"].trace_add("write",lambda *args:self.update_tile_count())
        self.continents=ContinentPicker(f,self.select_continents,self.buttons)
        self.continents.grid(row=3,column=0,columnspan=2,sticky="ew",pady=6)
        ttk.Label(f,text="Add combines checked continents with your tiles. Use only replaces the list. You can then adjust tiles on the map or above. "
                  "After changing scope, run Catalogue / plan before Start / Resume; existing history is retained.",
                  wraplength=950).grid(row=4,column=0,columnspan=2,sticky="w",pady=(4,10))
        self.entry("Project",5,"start","First acquisition date (YYYY-MM-DD)")
        self.entry("Project",6,"end","Last acquisition date (YYYY-MM-DD)")
        self.entry("Project",7,"gdal","GDAL Python executable")
        ttk.Button(f,text="Browse GDAL Python",command=self.choose_gdal).grid(row=8,column=1,sticky="w")
        self.vars['grouping']=tk.StringVar(value=next(iter(LABELS)))
        ttk.Label(f,text="Mosaic grouping").grid(row=9,column=0,sticky="w",pady=6)
        self.grouping_combo = ttk.Combobox(f, textvariable=self.vars["grouping"], values=list(LABELS),
                                          state="readonly", width=62)
        self.grouping_combo.grid(row=9, column=1, sticky="ew")
        self.grouping_note = tk.StringVar(value="Choose the grouping before the first Catalogue / plan.")
        ttk.Label(f, textvariable=self.grouping_note, wraplength=760).grid(row=10, column=1, sticky="w", pady=3)
        ttk.Label(f,text="Native 100 m, no reprojection. Optional hemisphere grouping combines selected latitude-band tiles within the same UTM zone, "
                  "UTC date, cycle and pass, separately north/south. Grouped batches may need more disk space. "
                  "Lowest quality code selects the paired elevation/quality; deterministic ties. "
                  "Preferred NASA versions and full filename history are retained. Map boundaries are for selection only; the processing grid stays unchanged.",
                  wraplength=800).grid(row=11,column=0,columnspan=2,sticky="w",pady=12)

    def update_tile_count(self) -> None:
        try:self.tile_count.set(f"{len(normalize_utm_tiles(self.vars['tiles'].get()))} tiles selected")
        except ValueError:self.tile_count.set("Check tile names (example: UTM35L)")

    def set_tiles(self, tiles) -> None:
        if self.busy:return
        self.vars["tiles"].set(", ".join(normalize_utm_tiles(tiles)))
        self.status.set("Tile selection changed. Save settings, then refresh Catalogue / plan before processing the new scope.")

    def select_continents(self, names, replace=False) -> None:
        if self.busy:return
        try:self.set_tiles(combine_continents(self.vars["tiles"].get(),names,replace=replace))
        except ValueError as exc:messagebox.showerror("Continent selection",str(exc),parent=self.root)

    def select_map(self) -> None:
        if self.busy:return
        try:TileMapDialog(self.root,normalize_utm_tiles(self.vars["tiles"].get()),self.set_tiles)
        except (ValueError,OSError) as exc:messagebox.showerror("Tile map",str(exc),parent=self.root)

    def _process_tab(self) -> None:
        """Use a single set of execution controls for both native groupings."""
        frame = self.tabs["Process"]
        ttk.Label(frame, text="Mosaic grouping (set in Project)").grid(row=0, column=0, sticky="w", padx=(0, 16))
        ttk.Label(frame, textvariable=self.vars["grouping"]).grid(row=0, column=1, sticky="w")
        self.vars["compression"] = tk.StringVar(value=COMPRESSION_LABEL_BY_VALUE["zstd"])
        ttk.Label(frame, text="Mosaic compression").grid(row=1, column=0, sticky="w")
        self.compression_combo = ttk.Combobox(frame, textvariable=self.vars["compression"],
                                               values=list(COMPRESSION_LABELS), state="readonly")
        self.compression_combo.grid(row=1, column=1, sticky="ew", pady=6)
        ttk.Label(frame, text="Applies to new mosaics. All choices preserve the original pixel values.").grid(
            row=2, column=0, columnspan=2, sticky="w")

        route = ttk.LabelFrame(frame, text="Processing mode", padding=8)
        route.grid(row=3, column=0, columnspan=2, sticky="ew", pady=8)
        self.mode = tk.StringVar(value="prepare")
        ttk.Radiobutton(route, text="Prepare locally for manual bucket upload", variable=self.mode,
                        value="prepare").grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(route, text="Fully automatic upload and Earth Engine ingestion", variable=self.mode,
                        value="automatic").grid(row=1, column=0, sticky="w")
        self.route_help = tk.StringVar()
        ttk.Label(route, textvariable=self.route_help, wraplength=740).grid(row=2, column=0, sticky="w", pady=3)
        self.overlap_ee = tk.BooleanVar(value=False)
        self.overlap_control = ttk.Checkbutton(route, text="Prepare the next batch while EE ingests the previous one",
                                               variable=self.overlap_ee)
        self.overlap_control.grid(row=3, column=0, sticky="w")
        self.prepare_ahead = tk.BooleanVar(value=False)
        self.ahead_control = ttk.Checkbutton(route, text="Prepare one batch ahead on disk during Cloud uploads",
                                             variable=self.prepare_ahead)
        self.ahead_control.grid(row=4, column=0, sticky="w")
        self.download_cleanup = tk.BooleanVar(value=False)
        self.cleanup_ahead_control = ttk.Checkbutton(route, text="Download next zone batch during verified cleanup (one writer)",
                                                    variable=self.download_cleanup)
        self.cleanup_ahead_control.grid(row=7, column=0, sticky="w")
        self.prepare_cleanup = tk.BooleanVar(value=False)
        self.prepare_cleanup_control = ttk.Checkbutton(route, text="Also prepare and upload complete groups during cleanup",
                                                       variable=self.prepare_cleanup)
        self.prepare_cleanup_control.grid(row=8, column=0, sticky="w")
        self.adaptive_downloads = tk.BooleanVar(value=False)
        self.adaptive_control = ttk.Checkbutton(route, variable=self.adaptive_downloads,
            text="Adaptive NASA downloads · slow down when mosaics are waiting to upload")
        self.adaptive_control.grid(row=9, column=0, sticky="w")
        self.retry_groups = tk.BooleanVar(value=False)
        ttk.Checkbutton(route, variable=self.retry_groups, text="Retry held extraction and mosaic groups once after other batches").grid(
            row=10, column=0, sticky="w")
        self.unattended_recovery = tk.BooleanVar(value=False)
        ttk.Checkbutton(route, variable=self.unattended_recovery,
            text="Unattended recovery · retry temporary NASA and Google outages while the app stays open").grid(
                row=11, column=0, sticky="w", pady=(5, 0))
        ttk.Label(route, text="Retries after 1, 5, 15 and 30 minutes, then hourly. Stop ends the wait. "
                  "Access, disk or source conflicts still need review.", wraplength=735).grid(
                      row=12, column=0, sticky="w", padx=(22, 0))
        self.prepare_ahead.trace_add("write", self.update_route_options)
        self.pending_options = ttk.Frame(route)
        self.pending_options.grid(row=5, column=0, sticky="w")
        self.group_pipeline = tk.BooleanVar(value=True)
        ttk.Checkbutton(route, text="Extract and mosaic verified groups while NASA downloads continue",
                        variable=self.group_pipeline).grid(row=6, column=0, sticky="w")
        self.entry(self.pending_options, 0, "max_pending_batches", "Maximum unfinished ingestion batches (1–8)", "2")
        self.mode.trace_add("write", self.update_route_options)
        self.overlap_ee.trace_add("write", self.update_route_options)
        self.zone_panel = ZonePanel(self, frame)
        self.zone_panel.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        self.zone_panel.refresh()
        self.download_cleanup.trace_add("write", self.update_route_options)
        self.advanced_visible = tk.BooleanVar(value=False)
        ttk.Checkbutton(frame, text="Show performance, storage and cleanup settings", variable=self.advanced_visible,
                        command=self.toggle_advanced).grid(row=5, column=0, columnspan=2, sticky="w", pady=4)
        self.advanced = ttk.Frame(frame, padding=(8, 0))
        self.advanced.columnconfigure(1, weight=1)
        self.advanced.grid(row=6, column=0, columnspan=2, sticky="ew")
        for row, (key, label, default) in enumerate((
            ("batch_mosaics", "Target maximum mosaics per batch", "50"),
            ("batch_source_gib", "Maximum source data per batch (GiB)", "2"),
            ("max_prepared_gib", "Pause at retained local mosaics (GiB)", "20"),
            ("min_free_gib", "Minimum free disk reserve (GiB)", "10"),
            ("download_threads", "Parallel downloads", "10"),
            ("download_batch", "NASA network batch size", "50"),
            ("extract_workers", "Extraction workers", "4"),
            ("mosaic_workers", "Mosaic workers", "4"),
        )):
            self.entry(self.advanced, row, key, label, default)
        self.intermediate = tk.BooleanVar(value=True)
        self.mosaic_cleanup = tk.BooleanVar(value=True)
        for control in (self.group_pipeline, self.vars["grouping"], self.intermediate):
            control.trace_add("write", self.update_route_options)
        self.update_route_options()
        ttk.Checkbutton(self.advanced, text="Clean downloaded and extracted files after verified processing",
                        variable=self.intermediate).grid(row=8, column=0, columnspan=2, sticky="w")
        ttk.Checkbutton(self.advanced, text="Clean local mosaics after verified EE ingestion and matching provenance",
                        variable=self.mosaic_cleanup).grid(row=9, column=0, columnspan=2, sticky="w")
        ttk.Label(self.advanced, text="Batches keep complete acquisition dates together. Prepared mosaics count "
                  "towards the local limit until removed. Configure Cloud transfers and staging limits in Cloud.",
                  wraplength=740).grid(row=10, column=0, columnspan=2, sticky="w", pady=5)
        self.toggle_advanced()

        self.start_after_plan = tk.BooleanVar(value=False)
        start_option = ttk.Checkbutton(self.process_actions, text="Start / Resume automatically after a successful catalogue plan",
                                       variable=self.start_after_plan)
        start_option.pack(side="top", anchor="w", pady=(0, 4))
        self.buttons.append(start_option)
        from swotflow_lite.earthdata_ui import prompt
        self.nasa_button = ttk.Button(self.process_actions, text="Authenticate NASA", command=lambda: prompt(self))
        self.nasa_button.pack(side="left")
        self.button(self.process_actions, "Catalogue / plan", self.catalogue_plan)
        self.button(self.process_actions, "Start / Resume", lambda: self.launch(
            "Processing", self.process_saved_plan, cloud=self.mode.get() == "automatic", completion_message=True))
        ttk.Button(self.process_actions, text="Stop after current stage", command=self.stop.set).pack(side="left")

    def process_saved_plan(self, project) -> str:
        result = runner.run(project, self.stop, self.emit, on_progress=self.report_progress)
        if self.stop.is_set() or self.stop.after_batch.is_set():
            return "Processing paused. Start / Resume keeps saved progress."
        if not isinstance(result, dict):
            return "Processing ended. Review Statistics."
        batches = result.get("batches", [])
        automatic = project.config["lite"]["mode"] == "automatic"
        done = {"ee_verified"} if automatic else {"ee_verified", "locally_ready"}
        pending = [b for b in batches if b["state"] not in done or b.get("cleanup_pending")]
        if pending or result.get("pipeline", {}).get("state") in {"attention", "storage_pause", "verification_pending"}:
            return (f"Processing ended with {len(pending)} of {len(batches)} batches outstanding. "
                    "No further retries are running. Review Statistics → Project integrity before Start / Resume.")
        return f"Processing finished. {len(batches)} batches {'verified in Earth Engine' if automatic else 'prepared or verified'}."

    def catalogue_plan(self) -> None:
        """Use the normal planner and Resume path in one project operation."""
        auto_start = self.start_after_plan.get()

        def plan_and_maybe_run(project: object) -> str:
            try:
                plan = planner.build_plan(project, self.emit, on_progress=self.report_progress, stop=self.stop)
            except InterruptedError:
                if self.stop.is_set():
                    return "Catalogue planning stopped. Previous plan preserved."
                raise
            if not plan["batches"]:
                return "Catalogue plan saved. No acquisitions to process for the selected scope."
            if self.stop.is_set():
                return "Catalogue plan saved. Stop requested. Use Start / Resume when ready."
            if not auto_start:
                return "Catalogue plan saved. Select Start / Resume when ready."
            self.events.put(("stage", "Catalogue plan saved. Starting processing in the selected mode."))
            return self.process_saved_plan(project)

        self.launch("NASA catalogue planning", plan_and_maybe_run, cloud=auto_start and self.mode.get() == "automatic",
                    completion_message=True)

    def toggle_advanced(self) -> None:
        if self.advanced_visible.get():
            self.advanced.grid()
        else:
            self.advanced.grid_remove()

    def update_route_options(self, *_args) -> None:
        automatic = self.mode.get() == "automatic"
        self.route_help.set("Uploads prepared mosaics to the bucket and verifies EE ingestion. Set the destination in Cloud."
                            if automatic else "Mosaics stay on disk until uploaded. Use Cloud to prepare and import a manual batch.")
        if automatic:
            self.overlap_control.grid()
            self.ahead_control.grid()
            self.overlap_control.configure(state="disabled" if self.prepare_ahead.get() else "normal")
            if self.prepare_ahead.get():
                self.route_help.set("Each finished mosaic can upload once its complete NASA source group is verified. "
                                    "Local preparation continues while Earth Engine ingests. The Cloud limits still apply.")
        else:
            self.overlap_control.grid_remove()
            self.ahead_control.grid_remove()
        if automatic and self.prepare_ahead.get() and self.group_pipeline.get():
            self.adaptive_control.grid()
        else:
            self.adaptive_control.grid_remove()
        if automatic and self.prepare_ahead.get() and LABELS.get(self.vars["grouping"].get()) == HEMISPHERE:
            self.cleanup_ahead_control.grid()
            self.cleanup_ahead_control.configure(state="normal" if self.group_pipeline.get() and self.intermediate.get() else "disabled")
            self.prepare_cleanup_control.grid()
            enabled = self.group_pipeline.get() and self.intermediate.get() and self.download_cleanup.get()
            self.prepare_cleanup_control.configure(state="normal" if enabled else "disabled")
        else:
            self.cleanup_ahead_control.grid_remove()
            self.prepare_cleanup_control.grid_remove()
        if automatic and (self.overlap_ee.get() or self.prepare_ahead.get()):
            self.pending_options.grid()
        else:
            self.pending_options.grid_remove()

    def update_grouping_lock(self) -> None:
        planned = self.project is not None and (self.project.root / "00_logs/lite_plan.json").is_file()
        self.grouping_combo.configure(state="disabled" if planned or self.busy else "readonly")
        self.grouping_note.set("The saved plan uses this grouping. Use a separate project and collection to choose another."
                               if planned else "Choose the grouping before the first Catalogue / plan.")

    def _cloud_tab(self) -> None:
        """Offer automatic transfer and explicit registration of manual uploads."""
        f=self.tabs["Cloud"]
        auth = ttk.Frame(f)
        auth.grid(row=0, column=0, columnspan=2, sticky="w", pady=6)
        ttk.Label(auth, text="Google authentication").pack(side="left", padx=(0, 8))
        self.button(auth, "Sign in with Google", self.google_sign_in)
        self.button(auth, "Check Cloud access", self.check_cloud_access)
        ttk.Label(auth, text="Check uses your saved sign-in. Sign in again only if needed.",
                  wraplength=355).pack(side="left", padx=(8, 0))
        self.project_field = self.entry("Cloud", 1, "cloud_project", "Google Cloud project ID")
        self.entry("Cloud", 2, "bucket", "Bucket name (without gs://)")
        self.cloud_hint = tk.StringVar()
        ttk.Label(f, textvariable=self.cloud_hint, wraplength=750).grid(row=3, column=0, columnspan=2, sticky="w")
        for key in ("cloud_project", "bucket"):
            self.vars[key].trace_add("write", self.update_cloud_hint)
        self.update_cloud_hint()
        self.entry("Cloud", 4, "destination", "EE ImageCollection ID")
        destination_options = ttk.Frame(f)
        destination_options.grid(row=5, column=0, columnspan=2, sticky="w", pady=5)
        self.numeric_orbit_ids = tk.BooleanVar(value=False)
        ttk.Checkbutton(destination_options, text="Use numeric cycle and pass IDs (Earth Engine FLOAT64 collections)",
                        variable=self.numeric_orbit_ids).pack(anchor="w")
        ttk.Label(destination_options, text="Use an empty collection for a new project. To extend a collection, reopen its "
                  "original Lite project so Resume and cleanup can use its source history.",
                  wraplength=750).pack(anchor="w")
        for row,key,label,value in ((0,"transfers","Concurrent Cloud transfers (1–16)","2"),(1,"ingestions","Maximum active EE ingestions","2"),
            (2,"staging_gib","Automatic staging cap (GiB)","3"),(3,"prefix","App-owned staging prefix","swotflow-lite")):
            self.entry("Cloud",row+6,key,label,value)
        self.cloud_cleanup=tk.BooleanVar(value=True)
        self.shared_bucket=tk.BooleanVar(value=False)
        cleanup_options = ttk.Frame(f)
        cleanup_options.grid(row=10,column=0,columnspan=2,sticky="w",pady=8)
        ttk.Checkbutton(cleanup_options, text="Count other projects’ objects toward the automatic staging cap",
                        variable=self.shared_bucket).pack(anchor="w")
        ttk.Label(cleanup_options, text="Optional bucket listings can add request charges. Other PCs can upload between checks. "
                  "For a strict limit, split the capacity between PCs.", wraplength=800).pack(anchor="w")
        ttk.Checkbutton(cleanup_options,text="Remove verified Cloud staging copies",variable=self.cloud_cleanup).pack(anchor="w")
        self.recover_staging = tk.BooleanVar(value=True)
        ttk.Checkbutton(cleanup_options, text="On interruption, release safely recoverable automatic uploads for local retry",
                        variable=self.recover_staging).pack(anchor="w")
        self.entry("Cloud",11,"manual_plan","Manual batch plan JSON")
        actions=ttk.Frame(f); actions.grid(row=12,column=0,columnspan=2,sticky="w",pady=10)
        self.button(actions,"Prepare manual batch",self.prepare_manual)
        self.button(actions,"Choose batch plan",self.choose_plan)
        self.button(actions,"Import / Resume bucket batch",self.import_manual)
        actions2=ttk.Frame(f); actions2.grid(row=13,column=0,columnspan=2,sticky="w",pady=8)
        self.button(actions2,"Upload ready local mosaics",self.upload_ready)
        self.button(actions2,"Sync EE / clean verified copies",lambda:self.launch("EE sync and cleanup",lambda p:self.sync_locked(p),cloud=True))
        self.button(actions2,"Setup guide",lambda:webbrowser.open((APP_ROOT/"docs/lite-setup.html").as_uri()))
        ttk.Label(f,text="Manual: prepare a batch plan, upload its listed TIFFs into its exact bucket folder using Cloud Console, then import. "
                  "Keep the project records on the controlling computer. Import sends no local raster bytes. It makes a generation-checked server-side "
                  "copy into an app-owned path, submits EE ingestion and removes both copies after verification. This briefly uses extra bucket storage. "
                  "Unlisted files are never adopted or deleted. The automatic staging cap cannot limit your browser uploads. "
                  "Switch upload routes within the same project; a separate project lacks the collection's earlier source history.",
                  wraplength=950).grid(row=14,column=0,columnspan=2,sticky="w",pady=12)

    def google_sign_in(self) -> None:
        """Authorize the Google account used for Storage and Earth Engine on this computer."""
        from swotflow.earthengine.cloud.auth import SignInCancelled, sign_in, sign_in_guidance
        if self.busy:
            return

        def authorize(project: object) -> str:
            cloud_id = project.config["cloud_upload"]["project"]
            try:
                if not sign_in(cloud_id, self.stop):
                    return "Google sign-in cancelled. " + sign_in_guidance(cloud_id)
            except SignInCancelled as error:
                return f"{error} {sign_in_guidance(cloud_id)}"
            return "Google sign-in saved on this computer. Choose Check Cloud access to verify the destination."

        self.launch("Google sign-in", authorize, cloud=True, completion_message=True)

    def check_cloud_access(self) -> None:
        """Read the selected bucket permissions and collection without submitting work."""
        from swotflow.earthengine.cloud.transport import GoogleTransport

        def check(project: object) -> str:
            config = CloudConfig.from_dict(project.config["cloud_upload"])
            config.validate()
            collection = project.config.get("destination_parent", "")
            if not collection.startswith("projects/") or "/assets/" not in collection:
                raise ValueError("Enter the full EE ImageCollection ID in Cloud.")
            transport = GoogleTransport(config)
            try:
                transport.bucket_info()
                asset = transport.asset(collection)
                if not asset or asset.get("type") != "IMAGE_COLLECTION":
                    raise ValueError("The destination must be an accessible Earth Engine image collection.")
            finally:
                transport.http.close()
            return f"Saved Google sign-in works. Bucket permissions checked for gs://{config.bucket}. Image collection readable: {collection}"

        self.launch("Checking Cloud access", check, cloud=True, completion_message=True)

    def update_cloud_hint(self, *_args) -> None:
        project = self.vars["cloud_project"].get().strip()
        bucket = self.vars["bucket"].get().strip()
        error = project_id_error(project, bucket) if project else ""
        if error:
            self.cloud_hint.set(error)
        elif project and project == bucket:
            self.cloud_hint.set("Project ID and bucket have the same name. Confirm that this is the project ID in Cloud Console.")
        else:
            self.cloud_hint.set("Example project ID: hardy-tenure-383607. Example bucket name: swot_hr100m.")
        self.project_field.state(["invalid"] if error else ["!invalid"])

    def _statistics_tab(self) -> None:
        """Restore detailed full-app accounting without adding pipeline mutations."""
        self.statistics_panel=StatisticsPanel(self.tabs["Statistics"],self.refresh_statistics,self.export_statistics,self.load_nasa_search)
        self.statistics_panel.pack(fill="both",expand=True)
        self.button(self.statistics_panel.actions, "Compare collections…", self.compare_collections)

    def compare_collections(self):
        """Only explicit comparisons make the additional inventory requests."""
        from tkinter import simpledialog
        from swotflow_lite.integrity import compare_collections
        from swotflow.earthengine.cloud.transport import GoogleTransport
        if self.busy or not self.project:
            return
        first = self.project.config["destination_parent"]
        second = simpledialog.askstring("Compare source lists", f"Compare {first} with another collection.\n"
            "Enter its full ID. This reads both EE inventories without modifying them.", parent=self.root)
        if not second:
            return

        def compare(project):
            transport = GoogleTransport(CloudConfig.from_dict(project.config["cloud_upload"]))
            try:
                return compare_collections(transport, first, second.strip())
            finally:
                transport.http.close()
        self.launch("Collection comparison", compare, save=False, on_success=self.statistics_panel.show_comparison)

    def new(self) -> None:
        """Create new data outside either app checkout."""
        root=filedialog.askdirectory(title="Choose a new, separate project folder")
        if root:
            try:self.apply(model.create(Path(root),Path(root).name))
            except Exception as exc:messagebox.showerror("New project",str(exc))

    def open(self) -> None:
        """Load an existing Lite project without migration."""
        path=filedialog.askopenfilename(title="Open Lite project",filetypes=[("Lite project","project.yaml")])
        if path:
            try:self.apply(model.open_project(Path(path).parent))
            except Exception as exc:messagebox.showerror("Open project",str(exc))

    def apply(self, project: object) -> None:
        """Populate controls without changing persistent project data."""
        self.run_progress.clear()
        self.run_progress.pack_forget()
        self.project=project;c=project.config;l=c["lite"];cloud=c.get("cloud_upload",{})
        values={"tiles":", ".join(c["download"].get("utm_tiles",[])),"start":c["download"].get("start_date",""),"end":c["download"].get("end_date",""),
            "gdal":c["gdal"]["python"],"destination":c.get("destination_parent",""),"cloud_project":cloud.get("project",""),"bucket":cloud.get("bucket",""),
            "transfers":cloud.get("concurrent_uploads",2),"ingestions":c["upload"].get("max_active_ingestions",2),"staging_gib":cloud.get("staging_limit_gib",3),"prefix":cloud.get("prefix","swotflow-lite"),
            "download_threads":c["download"]["threads"],"download_batch":c["download"]["batch_size"],"extract_workers":c["extract"]["workers"],"mosaic_workers":c["mosaic"]["workers"]}

        values.update({k:l[k] for k in ("batch_mosaics","batch_source_gib","max_prepared_gib","min_free_gib")})
        values['max_pending_batches']=l.get('max_pending_batches',2)
        values['compression']=COMPRESSION_LABEL_BY_VALUE[c['mosaic'].get('compression','none')]
        values['grouping']=next(label for label,mode in LABELS.items() if mode==c['mosaic'].get('grouping_mode',EXACT))
        values['zone_window']=next(label for label,window in WINDOWS.items() if window==l.get('zone_batch_window','adaptive'))
        for k,v in values.items():self.vars[k].set(str(v))
        self.update_grouping_lock()
        self.continents.reset()
        self.vars["manual_plan"].set(""); self.mode.set(l["mode"])
        self.intermediate.set(l["cleanup_intermediates"]);self.mosaic_cleanup.set(l["cleanup_mosaics"])
        self.cloud_cleanup.set(cloud.get("delete_after_verification",True))
        self.shared_bucket.set(cloud.get("shared_bucket", False))
        self.numeric_orbit_ids.set(cloud.get("numeric_orbit_ids", False))
        self.recover_staging.set(l.get("recover_staging", True))
        self.start_after_plan.set(l.get("start_after_plan", False))
        self.retry_groups.set(l.get("retry_groups", False))
        self.unattended_recovery.set(l.get("unattended_recovery", False))
        self.adaptive_downloads.set(l.get("adaptive_downloads", False))
        self.download_cleanup.set(l.get("download_during_cleanup", False))
        self.prepare_cleanup.set(l.get("prepare_during_cleanup", False))
        self.prepare_ahead.set(l.get("prepare_one_ahead", False))
        self.group_pipeline.set(l.get("process_verified_groups", True))
        self.overlap_ee.set(l.get('overlap_ee_ingestion',False))
        self.title.set(f"SWOTFlow v{__version__} — {project.root}")
        self.transfer.refresh()
        from swotflow_lite.handoff import PARKED
        if (project.root / PARKED).exists():
            self.status.set("This copy is paused for transfer. Continue in the imported project.")
        self.stats_generation+=1;self.statistics_panel.clear()
        if self.auto_statistics:self.refresh_statistics()

    def settings_from_controls(self, *, for_template: bool = False) -> dict:
        """Read the visible settings, including edits, without saving a project."""
        c=deepcopy(self.project.config);v={k:x.get().strip() for k,x in self.vars.items()}
        grouping=LABELS[v['grouping']]
        if not for_template and grouping!=c['mosaic'].get('grouping_mode',EXACT) and (self.project.root/'00_logs/lite_plan.json').exists():
            raise ValueError('Choose mosaic grouping before the first Catalogue / plan. Use a separate project and collection to change an existing planned workflow; its history remains unchanged.')
        c['mosaic']['grouping_mode']=grouping
        c['mosaic']['compression']=COMPRESSION_LABELS[v['compression']]
        c["download"].update(utm_tiles=normalize_utm_tiles(v["tiles"]),start_date=v["start"],end_date=v["end"],threads=int(v["download_threads"]),batch_size=int(v["download_batch"]))
        c["extract"]["workers"]=int(v["extract_workers"]);c["mosaic"]["workers"]=int(v["mosaic_workers"])
        c["gdal"]["python"]=v["gdal"];c["destination_parent"]=v["destination"]
        if not for_template and c["destination_parent"] != self.project.config.get("destination_parent"):
            plan_path = self.project.root / "00_logs" / "lite_plan.json"
            if plan_path.is_file():
                plan = json.loads(plan_path.read_text(encoding="utf-8"))
                if plan.get("science") != planner.science_identity(c):
                    raise ValueError("This project already has a catalogue plan for another Earth Engine collection. "
                                     "Keep its original destination to Resume, or create a separate Lite project "
                                     "and choose the new collection before Catalogue / plan.")
        c["cloud_upload"]["auth_mode"] = "browser"
        c["cloud_upload"]["numeric_orbit_ids"] = self.numeric_orbit_ids.get()
        if self.shared_bucket.get() or "shared_bucket" in c["cloud_upload"]:
            c["cloud_upload"]["shared_bucket"] = self.shared_bucket.get()
        c["cloud_upload"].update(project=v["cloud_project"],bucket=v["bucket"],prefix=v["prefix"],concurrent_uploads=int(v["transfers"]),staging_limit_gib=float(v["staging_gib"]),delete_after_verification=self.cloud_cleanup.get())
        c["upload"].update(backend="gcs",max_active_ingestions=int(v["ingestions"]),completion_mode="wait_for_ee")
        c["lite"].update(mode=self.mode.get(),batch_mosaics=int(v["batch_mosaics"]),cleanup_intermediates=self.intermediate.get(),cleanup_mosaics=self.mosaic_cleanup.get(),zone_batch_window=WINDOWS[v["zone_window"]])
        c["lite"]["start_after_plan"] = self.start_after_plan.get()
        c["lite"]["retry_groups"] = self.retry_groups.get()
        c["lite"]["unattended_recovery"] = self.unattended_recovery.get()
        c["lite"]["adaptive_downloads"] = self.adaptive_downloads.get()
        c["lite"]["prepare_one_ahead"] = self.prepare_ahead.get()
        c["lite"]["download_during_cleanup"] = self.download_cleanup.get()
        c["lite"]["prepare_during_cleanup"] = self.prepare_cleanup.get()
        c["lite"]["process_verified_groups"] = self.group_pipeline.get()
        c["lite"]["recover_staging"] = self.recover_staging.get()
        c["lite"]["overlap_ee_ingestion"] = self.overlap_ee.get()
        from swotflow_lite.overlap import completion_mode, enabled
        c["upload"]["completion_mode"] = completion_mode(c)
        try:
            pending = int(v["max_pending_batches"])
            if not 1 <= pending <= 8:
                raise ValueError
        except ValueError:
            if enabled(c):
                raise ValueError("Maximum unfinished ingestion batches must be a whole number between 1 and 8.") from None
            # A hidden, unfinished edit must not block a sequential or prepare-only run.
            pending = self.project.config["lite"].get("max_pending_batches", 2)
        c["lite"]["max_pending_batches"] = pending
        if not 1 <= c['cloud_upload']['concurrent_uploads'] <= 16:
            raise ValueError('Concurrent Cloud transfers must be between 1 and 16.')
        if any(value < 1 for value in (c['download']['threads'],c['download']['batch_size'],c['extract']['workers'],c['mosaic']['workers'])):
            raise ValueError('Download, extraction and mosaic worker counts and network batch size must be positive.')
        for k in ("batch_source_gib","max_prepared_gib","min_free_gib"):c["lite"][k]=float(v[k])
        c["cleanup"].update(mosaics_enabled=self.mosaic_cleanup.get(),mosaic_policy="confirmed_ingestion")
        return c

    def save(self) -> bool:
        """Save editable controls without changing the running worker."""
        if not self.project:return False
        try:
            c = self.settings_from_controls()
            self.vars["max_pending_batches"].set(str(c["lite"]["max_pending_batches"]))
            changed=requested_scope(c)!=requested_scope(self.project.config) or c.get("destination_parent")!=self.project.config.get("destination_parent")
            from swotflow_lite.handoff import assert_writable, settings_lock
            with settings_lock(self.project.root):
                assert_writable(self.project.root)
                self.project.config=c;save_project(self.project)
            if changed:
                self.stats_generation+=1;self.statistics_panel.clear("Scope changed. Refresh Statistics and Catalogue / plan for the new selection.")
            self.status.set("Settings saved. Resume keeps recorded scientific work.");return True
        except (ValueError,OSError,RuntimeError) as exc:messagebox.showerror("Settings",str(exc));return False

    def choose_gdal(self) -> None:
        path=filedialog.askopenfilename(title="GDAL environment Python executable")
        if path:self.vars["gdal"].set(path)

    def choose_plan(self) -> None:
        path=filedialog.askopenfilename(title="Choose manual batch plan",filetypes=[("JSON batch plan","*.json")])
        if path:self.vars["manual_plan"].set(path)

    def prepare_manual(self) -> None:
        """Export one expected manual batch with its exact upload folder."""
        def task(p: object) -> None:
            from swotflow_lite.manual_import import prepare_manual_batch
            batch=datetime.now().strftime("%Y%m%dT%H%M%S")
            path=p.root/"00_logs/manual_batches"/(batch+".json")
            from swotflow_lite.handoff import cloud_operation
            with cloud_operation(p, self.emit):
                worker=runner.make_cloud_worker(p)
                prefix="manual-upload/"+worker.owner+"/"+batch
                try:result=prepare_manual_batch(worker,path,prefix,limit=p.config["lite"]["batch_mosaics"])
                finally:worker.report.write()
            self.events.put(("plan",str(path)))
            self.emit("Manual batch prepared: "+str(path)+"; upload folder: gs://"+p.config["cloud_upload"]["bucket"]+"/"+prefix+"/")
            self.emit(json.dumps(result,default=str)[:800])
        self.launch("Prepare manual upload batch",task,cloud=True)

    def import_manual(self) -> None:
        path=Path(self.vars["manual_plan"].get())
        def task(p: object) -> None:
            from swotflow_lite.manual_import import import_manual_batch
            from swotflow_lite.handoff import cloud_operation
            with cloud_operation(p, self.emit):
                worker=runner.make_cloud_worker(p)
                try:result=import_manual_batch(worker,path,wait_for_ee=True,stop_event=self.stop)
                finally:worker.report.write()
            self.emit(json.dumps(result,default=str))
            self.sync_locked(p)
        self.launch("Import manual bucket batch",task,cloud=True)

    def sync_locked(self, project: object) -> None:
        from swotflow_lite.handoff import cloud_operation
        with cloud_operation(project, self.emit):runner.sync_and_cleanup(project,self.emit)

    def upload_ready(self) -> None:
        def task(p: object) -> None:
            from swotflow.earthengine.uploader import main
            from swotflow_lite.handoff import cloud_operation
            with cloud_operation(p, self.emit):
                result=main(["--config",str(runner.cloud_config_path(p)),"--yes"])
                self.emit(f"Cloud upload returned {result}; pending/failed files are retained.")
                runner.sync_and_cleanup(p,self.emit)
        self.launch("Upload prepared local mosaics",task,cloud=True)

    def stats_context(self) -> tuple:
        """Reject delayed results after changing project or scientific scope."""
        return (str(self.project.root) if self.project else "",self.stats_generation)

    def show_stats(self, p: object, context: tuple | None=None) -> None:
        """Read the full history; persist a compact summary instead of rewriting all tables."""
        result=statistics.snapshot(p)
        from swotflow_lite.handoff import PARKED
        if not (p.root / PARKED).exists():
            model.write_json(p.root/"00_logs/lite_statistics.json",{k:v for k,v in result.items() if k not in {"tables","definitions"}})
        self.events.put(("stats",(context,result)))

    def refresh_statistics(self) -> None:
        """Refresh off the UI thread without stopping, starting or locking a pipeline."""
        if not self.project:return
        if self.stats_busy:self.stats_pending=True;return
        self.stats_busy=True;self.stats_pending=False;self.stats_started=time.monotonic()
        context=self.stats_context();project=deepcopy(self.active_project or self.project)
        self.statistics_panel.summary.set("Refreshing local Statistics… processing continues independently.")
        def work() -> None:
            try:self.show_stats(project,context)
            except Exception as exc:self.events.put(("stats_error",(context,str(exc))))
        threading.Thread(target=work,daemon=True,name="lite-statistics").start()

    def statistics_selected(self,event: object=None) -> None:
        if self.notebook.select() == str(self.home) and not self.busy:
            self.log.pack_forget()
        elif not self.log.winfo_manager():
            self.log.pack(fill="both",padx=12,pady=(0,8))
        if self.auto_statistics and self.notebook.tab(self.notebook.select(),"text")=="Statistics":self.refresh_statistics()

    def poll_statistics(self) -> None:
        if self.busy and not self.stats_busy and time.monotonic()-self.stats_last>=self.stats_interval and self.notebook.tab(self.notebook.select(),"text")=="Statistics":
            self.refresh_statistics()
        self.root.after(30000,self.poll_statistics)

    def load_nasa_search(self,scan_id: str) -> None:
        if not self.project or self.stats_busy:return
        self.stats_busy=True;context=self.stats_context();project=deepcopy(self.project)
        def work() -> None:
            try:self.events.put(("nasa_result",(context,nasa_search_details(project,scan_id))))
            except Exception as exc:self.events.put(("stats_error",(context,str(exc))))
        threading.Thread(target=work,daemon=True,name="lite-nasa-history").start()

    def export_statistics(self) -> None:
        if not self.statistics_panel.result:
            messagebox.showinfo("Statistics","Refresh Statistics first.",parent=self.root);return
        folder=filedialog.askdirectory(title="Export all Statistics tables")
        if folder:
            try:
                path=export_statistics(self.statistics_panel.result,Path(folder))
                self.status.set("Complete Statistics exported to "+str(path))
            except OSError as exc:messagebox.showerror("Statistics export",str(exc),parent=self.root)

    def launch(self, label: str, task: object, *, save: bool=True, needs_project: bool=True, cloud: bool=False,
               completion_message: bool=False, on_success=None) -> None:
        """Run an operation on frozen settings and report progress to the GUI."""
        if self.busy:return
        if needs_project and not self.project:
            messagebox.showinfo("Project required","Create or open a Lite project first.");return
        if cloud:
            error = project_id_error(self.vars["cloud_project"].get().strip(), self.vars["bucket"].get().strip())
            if error:
                self.notebook.select(self.cloud_page)
                self.project_field.focus_set()
                messagebox.showerror("Check Cloud settings", error, parent=self.root)
                return
        if save and not self.save():return
        project=deepcopy(self.project);self.active_project=project;self.busy=True;self.stop.clear()
        self.update_grouping_lock()
        for button in self.buttons:button.configure(state="disabled")
        self.transfer.refresh(label)
        self.status.set(label+" running…")
        if not self.log.winfo_manager():
            self.log.pack(fill="both",padx=12,pady=(0,8))
        self.run_progress.pack(fill="x", padx=12, pady=(0, 4), before=self.log)
        self.run_progress.start(label)
        def background() -> None:
            try:
                with macos_activity():
                    result = task(project)
                message = result if completion_message else label+" finished. Review pending/attention counts."
                if cloud and project and label not in {"Google sign-in", "Checking Cloud access"}:
                    from swotflow_lite.integrity import remaining_cleanup, cleanup_message
                    try:
                        pending = remaining_cleanup(project)
                        if pending:
                            message = f"{message} {cleanup_message(pending)}"
                    except Exception as exc:
                        message += f" Cleanup status unavailable ({type(exc).__name__}). Check Cloud and Statistics."
                self.events.put(("done", message))
                if on_success is not None:
                    self.events.put(("ui_result", (on_success, result)))
            except Exception as exc:
                self.events.put(("error",str(exc)))
        threading.Thread(target=background,daemon=False).start()

    def report_progress(self, snapshot) -> None:
        self.events.put(("progress", snapshot))

    def emit(self, text: str) -> None:
        self.events.put(("log",str(text)))

    def drain(self) -> None:
        """Marshal progress and results onto the Tk thread."""
        try:
            deadline = time.monotonic() + 0.025
            for _ in range(150):
                if time.monotonic() >= deadline:
                    break
                kind,value=self.events.get_nowait()
                if kind in {"stats","stats_error","nasa_result"}:
                    context,payload=value;self.stats_busy=False;self.stats_last=time.monotonic()
                    if kind in {"stats","stats_error"}:
                        self.stats_interval=max(60.0, 3 * (self.stats_last-self.stats_started))
                    if context==self.stats_context():
                        if kind=="stats":self.statistics_panel.render(payload)
                        elif kind=="nasa_result":self.statistics_panel.show_search(payload)
                        else:self.statistics_panel.clear("Statistics unavailable: "+payload+". Processing was not stopped; refresh to retry.")
                    if self.stats_pending:self.refresh_statistics()
                elif kind == "progress":
                    self.run_progress.update_work(value)
                elif kind=="plan":self.vars["manual_plan"].set(value)
                elif kind=="ui_result":
                    callback, result = value
                    try:
                        callback(result)
                    except (ValueError, OSError, RuntimeError) as exc:
                        messagebox.showerror("Project transfer", str(exc), parent=self.root)
                else:
                    self.log.configure(state="normal");self.log.insert("end",value+"\n");self.log.see("end");self.log.configure(state="disabled")
                    if kind == "log":
                        self.run_progress.activity(value)
                    if kind == "stage":
                        self.status.set(value)
                    if kind in {"done","error"}:
                        self.run_progress.finish()
                        self.busy=False;self.active_project=None;self.status.set(value)
                        self.update_grouping_lock()
                        for button in self.buttons:button.configure(state="normal")
                        self.transfer.finished()
                        if kind=="error":messagebox.showerror("Operation needs attention",value)
                        if self.auto_statistics and not value.startswith("Collection comparison"):
                            self.refresh_statistics()
        except Empty:pass
        # Limit the text widget only. Full stage logs, Statistics and exports stay on disk.
        if int(self.log.index("end-1c").split(".")[0]) > 3000:
            self.log.configure(state="normal");self.log.delete("1.0", "1001.0");self.log.configure(state="disabled")
        self.root.after(20 if not self.events.empty() else 150,self.drain)

    def check_for_updates(self) -> None:
        if self.busy:
            return
        if self.update_dialog is not None:
            self.update_dialog.lift()
            return
        from swotflow_lite.update_ui import UpdateDialog
        self.update_dialog = UpdateDialog(self)

    def close(self) -> None:
        if self.update_dialog is not None and self.update_dialog.installing:
            self.update_dialog.lift()
            return
        if not self.busy:
            self.root.destroy()
            return
        if self.stop.is_set():
            self.status.set("Stop requested. Wait for the active operation to finish before closing.")
            return
        if messagebox.askyesno("Stop the active operation?",
                "Choose Yes to request a stop and keep SWOTFlow open until the current step settles.\n\n"
                "Choose No to keep working, including automatic retries.", default="no", parent=self.root) and self.busy:
            self.stop.set()
            self.status.set("Stop requested. Wait for the current stage or Cloud verification to finish before closing.")


def main() -> int:
    """Launch the separate Lite application."""
    import os
    import traceback
    from swotflow_lite.update_boot import RESTART, STARTUP_FAILED
    try:
        root = tk.Tk()
        app = LiteApp(root)
    except Exception:
        traceback.print_exc()
        return STARTUP_FAILED
    if notice := os.environ.get("SWOTFLOW_LITE_UPDATE_NOTICE"):
        app.status.set(notice)
    root.mainloop()
    return RESTART if app.restart_for_update else 0
