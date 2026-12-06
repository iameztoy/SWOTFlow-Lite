"""Windows background processing must preserve logs without opening a console."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

from swotflow.core.gdal import check_gdal_runtime
from swotflow.processing.automation import run_subprocess_stage
from swotflow_lite.app_update import run_command


class BackgroundWorkerTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows console and process-pool behavior")
    def test_stage_and_pool_have_no_visible_console_and_report_progress_and_failure(self):
        worker_code = textwrap.dedent("""\
            from concurrent.futures import ProcessPoolExecutor
            import ctypes
            from ctypes import wintypes
            import sys

            def visible_console():
                get_window = ctypes.windll.kernel32.GetConsoleWindow
                get_window.restype = wintypes.HWND
                is_visible = ctypes.windll.user32.IsWindowVisible
                is_visible.argtypes = [wintypes.HWND]
                return bool(is_visible(get_window()))

            if __name__ == "__main__":
                print("stage console visible:", visible_console())
                with ProcessPoolExecutor(max_workers=1) as pool:
                    print("pool console visible:", pool.submit(visible_console).result(30))
                print("GEEUP_PROGRESS\\textract\\t1\\t2\\thalfway", flush=True)
                print("synthetic error", file=sys.stderr)
                sys.exit(7)
            """)
        with tempfile.TemporaryDirectory() as directory:
            worker = Path(directory) / "probe.py"
            log = Path(directory) / "stage.log"
            worker.write_text(worker_code, encoding="utf-8")
            updates = []
            with mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as start:
                status, tail = run_subprocess_stage(
                    [sys.executable, str(worker)], log, stage="extract",
                    progress_callback=lambda *args: updates.append(args),
                )
            self.assertTrue(start.call_args.kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW)
            self.assertEqual(status, 7, tail)
            self.assertIn("stage console visible: False", tail)
            self.assertIn("pool console visible: False", tail)
            self.assertIn("synthetic error", log.read_text(encoding="utf-8"))
            self.assertIn(("", "extract", "running", "[1/2] halfway"), updates)

    def test_runtime_and_update_checks_are_noninteractive(self):
        result = subprocess.CompletedProcess([], 3, stdout="probe output", stderr="probe error")
        with mock.patch.object(subprocess, "run", return_value=result) as run:
            check = check_gdal_runtime(Path(sys.executable))
            self.assertEqual((check.returncode, check.stdout, check.stderr), (3, "probe output", "probe error"))
            self.assertEqual(run_command([sys.executable, "--version"], Path.cwd(), 10), 3)
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(call.kwargs["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))
