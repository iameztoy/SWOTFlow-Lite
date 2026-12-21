"""Exercise the tagged Windows launcher with synthetic services and real saved project files."""
from pathlib import Path
import json
import os
import subprocess
import sys
import time
import traceback
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path.cwd()))
from swotflow_lite import __version__, planner, project, runner, update_boot
from swotflow.processing import automation, download
from tests.test_download_tool import FakeEarthaccess, FakeGranule
from tests.test_lite_grouping import name

TARGET = "0.24.1"
COMMIT = os.environ.get("GITHUB_SHA")


def exercise():
    from swotflow.core.gdal import build_gdal_runtime_env
    from swotflow.project.model import save_project
    from tests.test_lite_partial_batch import PartialBatchTests

    python = os.environ["GDAL_PYTHON"]
    def create(path):
        source = ("from tests.test_lite_partial_batch import PartialBatchTests; "
                  "import sys; PartialBatchTests.write_source(sys.argv[1])")
        subprocess.run([python, "-B", "-c", source, str(path)], env=build_gdal_runtime_env(python), check=True)

    assert "v" + __version__ == os.environ["BEFORE"]
    t = PartialBatchTests()
    t.write_source = create
    if "CI_LITE_PROJECT" in os.environ:
        # A new empty directory on the hosted runner, outside the two app trees.
        data_root = Path(os.environ["CI_LITE_PROJECT"])
        assert os.environ.get("GITHUB_ACTIONS") == "true" and not any(data_root.iterdir())
        assert data_root == data_root.resolve()
        create_project = project.create
        with mock.patch.object(project, "create", side_effect=lambda _, title: create_project(data_root, title)):
            t.setUp()
    else:
        t.setUp()
    try:
        # Keep the original application, updated application and project separate.
        folder = t.orig.parent
        os.environ["TEST_FIXTURES"] = str(folder)
        os.environ["TEST_PROJECT"] = str(t.project.root)
        print("Saved project location", t.project.root, "resolved", t.project.root.resolve(), flush=True)
        t.config["gdal"]["python"] = python
        t.config["lite"].update(mode="automatic", prepare_one_ahead=True, unattended_recovery=True,
                                retry_groups=True, cleanup_mosaics=True)
        t.config.update(destination_parent="projects/example/assets/collection")
        t.config["cloud_upload"].update(project="example-project", bucket="fixture-staging")
        t.config["upload"].update(fail_fast=False)
        t.config["download"].update(batch_size=50)
        save_project(t.project)
        t.names = ([name(t.tiles[i % 2], scene=f"{i+1:03d}F", orbit="042") for i in range(11)] +
                   [name(t.tiles[i % 2], scene=f"{i%8+1:03d}F", orbit=f"{100+i//8:03d}") for i in range(56)])
        t.bytes = dict.fromkeys(t.names, t.orig.read_bytes())
        t.catalogue()
        t.batch.update(id=t.day, state="pending", source_bytes=sum(map(len, t.bytes.values())), detail="")
        plan = dict(schema_version=1, scope=dict(tiles=t.tiles, start=t.day, end=t.day),
                    science=planner.science_identity(t.config), batches=[t.batch], scans=[])
        project.write_json(t.project.root / "00_logs/lite_plan.json", plan)
        project.write_json(folder / "service.json", dict(day=t.day, scan=t.preview.history_scan_id,
                           data=str(t.orig), files={g.file_name:g.source for g in t.preview.granules}))

        # Let the real launcher select the Python and working directory for each
        # child. Add only a test driver before the unchanged Tk entry point.
        call = subprocess.call
        launches = []
        def observed(command, **kwargs):
            assert command[1:3] == ["-E", "-c"]
            script = f"import runpy; runpy.run_path({str(Path(__file__).resolve())!r}, run_name='ui_test')\n"
            rc = call([*command[:3], script + command[3]], **kwargs)
            launches.append((update_boot.source_version(kwargs["cwd"]), rc))
            assert len(launches) <= 2
            return rc

        with mock.patch.object(subprocess, "call", observed):
            assert update_boot.launch() == 0
        assert launches == [(__version__, update_boot.RESTART), (TARGET, 0)], launches
        assert (folder / "passed").exists()
        print("Verified actual launcher restarts and exit codes", launches)
    finally:
        t.doCleanups()


def simulate_services(folder, old):
    import requests
    from swotflow.earthengine.cloud import worker
    from swotflow_lite.earthdata_session import session
    from tests.test_cloud_upload import FakeTransport, MemorySecrets

    recorded = json.loads((folder / "service.json").read_text())
    granules = []
    for filename, metadata in recorded["files"].items():
        granule = FakeGranule(filename, concept_id=metadata["meta"]["concept-id"])
        granule.update(metadata)
        granules.append(download.normalize_granule(granule))
    preview = download.DownloadPreview(download.DownloadQuery("fixture", (recorded["day"],)*2, []),
                                       granules, recorded["scan"])
    source = Path(recorded["data"]).read_bytes()
    fetched = []
    def fetch(granules, local_path, **kwargs):
        paths = [Path(local_path) / g.name for g in granules]
        for path in paths:
            if old and "_042_" not in path.name:
                continue
            path.write_bytes(source)
            fetched.append(path.name)
        if any(not p.exists() for p in paths):
            raise RuntimeError("Simulated. Status code: 502")
        return paths

    service = FakeEarthaccess([])
    service.download = fetch
    download.import_earthaccess = lambda: service
    automation.build_download_preview = download.build_download_preview = lambda *a, **k: preview
    session.acquire = lambda **kw: SimpleNamespace(get=service.download)
    requests.Session.send = mock.Mock(side_effect=AssertionError("Unexpected service request"))
    cloud = FakeTransport()
    if not old:
        for key, value in json.loads((folder / "cloud.json").read_text()).items():
            setattr(cloud, key, value)
    cloud.upload_isolated = cloud.upload
    cloud.complete_after = 1
    cloud.ee.data.listAssets.side_effect = lambda _: {"assets": list(cloud.assets.values())}
    cloud.ee.data.listOperations.return_value = []
    check = cloud.operation
    def confirm(key):
        result = check(key)
        if result["done"]:
            asset = cloud.assets[cloud.operations[key]["manifest"]["name"]]
            for band in asset["bands"]:
                band["grid"] = dict(crsCode="EPSG:32735", dimensions=dict(width=8, height=6),
                                    affineTransform=dict(translateX=500050, scaleX=100,
                                                         translateY=900050, scaleY=-100))
        return result

    cloud.operation = confirm
    worker.GoogleTransport = lambda *_: cloud
    worker.SessionSecrets = lambda *_: MemorySecrets()
    make = runner.make_cloud_worker
    def create_worker(project):
        w = make(project)
        w.config.execution.task_poll_seconds = .05
        return w

    runner.make_cloud_worker = create_worker
    runner.sync_and_cleanup = mock.Mock()  # Avoid the separate live Google login.
    return cloud, fetched


def interrupt_journal(ui, cloud, root):
    """Hold a real SQLite write lock after a simulated EE acceptance in the new app."""
    import sqlite3
    from swotflow.project import contention

    # Shorten only the test thresholds. The launcher, retry waits and SQLite are real.
    contention.BUSY_SECONDS = 0.1
    contention.REOPEN_SECONDS = 0.5
    contention.STALL_SECONDS = 2.5
    messages = []
    emit, submit = ui.emit, cloud.submit
    blocker = None

    def accepted(request_id, manifest):
        nonlocal blocker
        operation = submit(request_id, manifest)
        if len(cloud.requests) == 2:  # First new request after Resume.
            path = root / "00_logs" / "cloud_uploads.sqlite3"
            blocker = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)
            blocker.execute("BEGIN IMMEDIATE")
        return operation

    def observe(text):
        nonlocal blocker
        if text.startswith("Database ") and "cloud_uploads.sqlite3" in text:
            messages.append(text)
            print(text, flush=True)
            if text.startswith("Database stalled") and blocker is not None:
                blocker.rollback()
                blocker.close()
                blocker = None
        emit(text)

    cloud.submit, ui.emit = accepted, observe
    return messages


def add_driver():
    from tkinter import filedialog, messagebox, ttk
    from swotflow_lite import app, statistics

    root = Path(os.environ["TEST_PROJECT"])
    folder = Path(os.environ["TEST_FIXTURES"])
    plan_path = root / "00_logs/lite_plan.json"
    old = __version__ != TARGET
    if old:
        # Simulate release discovery only. Fetch and verify the actual candidate
        # tree and archive through the installed updater before tagging it.
        from swotflow_lite import app_update
        metadata = app_update.metadata
        def candidate(path):
            if path == "releases/latest":
                return dict(tag_name="v" + TARGET, draft=False, prerelease=False)
            if path == "commits/v" + TARGET:
                path = "commits/" + COMMIT
            return metadata(path)
        app_update.metadata = candidate
    cloud, fetched = simulate_services(folder, old)
    print("Opening the native GUI for", __version__, flush=True)
    errors = []
    filedialog.askopenfilename = lambda **kw: str(root / "project.yaml")
    messagebox.showerror = messagebox.showinfo = lambda title, msg, **kw: errors.append((title, msg))
    save = mock.Mock(return_value=True)
    messagebox.askyesnocancel = save
    constructor = app.LiteApp

    def drive(ui):
        def read():
            return json.loads(plan_path.read_text(encoding="utf-8"))

        def button(label):
            todo = [ui.root]
            while todo:
                widget = todo.pop()
                if isinstance(widget, ttk.Button) and widget.cget("text") == label:
                    return widget
                todo.extend(widget.winfo_children())
            raise AssertionError(label)

        assert ui.project is None and ui.notebook.select() == str(ui.home)
        if not old:
            assert plan_path.read_bytes() == (folder / "paused.json").read_bytes()
        ui.open()
        assert not errors and ui.project is not None, errors
        assert ui.project.root == root
        assert ui.mode.get() == "automatic" and ui.unattended_recovery.get()
        assert ui.retry_groups.get() and ui.mosaic_cleanup.get()
        ui.notebook.select(next(t for t in ui.notebook.tabs() if ui.notebook.tab(t, "text") == "Process"))
        start = button("Start / Resume")
        update = button("Check for updates…")
        if not old:
            contention_log = interrupt_journal(ui, cloud, root)
        start.invoke()
        assert ui.busy and update.instate(["disabled"]), errors
        if old:
            while read().get("pipeline", {}).get("state") != "waiting_for_nasa":
                assert ui.busy, ui.status.get()
                yield
            button("Stop after current stage").invoke()
        while ui.busy or ui.stats_busy:
            yield
        assert not errors, errors
        assert update.instate(["!disabled"])
        saved = read()
        print(ui.status.get(), saved["pipeline"]["state"], "fetched", len(fetched), flush=True)
        if old:
            assert saved["pipeline"]["state"] == "paused"
            assert len(set(fetched)) == 11 and len(cloud.requests) == 1
            assert len(statistics.snapshot(ui.project)["tables"]["download_gaps"]) == 56
            (folder / "paused.json").write_bytes(plan_path.read_bytes())
            project.write_json(folder / "cloud.json", {key:getattr(cloud, key)
                               for key in ["requests", "assets", "operations", "objects"]})
            print("Stopped with one group submitted and 56 outstanding originals. Checking GitHub.", flush=True)
            update.invoke()
            dialog = ui.update_dialog
            while dialog.timer is not None:
                yield
            assert dialog.action.cget("text") == "Install v" + TARGET, dialog.status.get()
            assert dialog.release.commit == COMMIT
            dialog.action.invoke()
            while dialog.timer is not None:
                yield
            assert dialog.action.cget("text") == "Restart Lite", dialog.status.get()
            dialog.action.invoke()
            assert ui.restart_for_update and save.call_count == 1
        else:
            assert saved["pipeline"]["state"] == "complete", saved["pipeline"]
            assert any("Reopening" in m for m in contention_log), contention_log
            assert any(m.startswith("Database stalled") for m in contention_log), contention_log
            assert contention_log[-1].startswith("Database available"), contention_log
            assert len(fetched) == len(set(fetched)) == 56 and all("_042_" not in n for n in fetched)
            assert runner.verified_sources(ui.project) == saved["batches"][0]["expected"]
            assert len(runner.verified_sources(ui.project)) == 67
            assert len(cloud.requests) == len(set(cloud.requests)) == len(cloud.assets) == 8
            assert not cloud.objects and not statistics.snapshot(ui.project)["tables"]["download_gaps"]
            start.invoke()
            while ui.busy or ui.stats_busy:
                yield
            assert not errors and len(fetched) == 56 and len(cloud.requests) == 8
            assert read()["pipeline"]["state"] == "complete"
            print("All 67 originals verified in eight simulated EE assets. Repeat Resume did no additional transfers.")
            (folder / "passed").touch()
            ui.root.destroy()

    def create(root):
        ui = constructor(root)
        actions = drive(ui)
        deadline = time.monotonic() + 180
        def step():
            try:
                assert not errors, errors
                assert time.monotonic() < deadline, ui.status.get()
                next(actions)
                root.after(100, step)
            except StopIteration:
                return
            except Exception:
                traceback.print_exc()
                print(ui.log.get("end -12 lines", "end"), flush=True)
                root.destroy()
        root.after(50, step)
        return ui
    app.LiteApp = create


if __name__ == "__main__":
    exercise()
elif __name__ == "ui_test":
    add_driver()
