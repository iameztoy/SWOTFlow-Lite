"""Build the one-time updater from committed application files (git archive, no local data)."""
import argparse
import ast
import io
import json
from pathlib import Path
import subprocess
from zipfile import ZipFile, ZIP_DEFLATED


def build(repo: Path, output: Path, revision="HEAD") -> None:
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo)

    commit = git("rev-parse", "--verify", revision + "^{commit}").decode().strip()
    prefix = f"SWOTFlow-Lite-{commit}/"
    archive = git("-c", "core.autocrlf=false", "archive", "--format=zip", "--prefix=" + prefix, commit)
    tree = []
    for row in git("ls-tree", "-r", "-l", "-z", commit).decode().split("\0"):
        if row:
            meta, path = row.split("\t", 1)
            mode, kind, sha, size = meta.split()
            tree.append(dict(path=path, mode=mode, type=kind, sha=sha, size=int(size)))
    with ZipFile(io.BytesIO(archive)) as source, ZipFile(output, "x", ZIP_DEFLATED) as result:
        init = source.read(prefix + "swotflow_lite/__init__.py").decode()
        version = next(ast.literal_eval(stmt.value) for stmt in ast.parse(init).body
                       if isinstance(stmt, ast.Assign) and stmt.targets[0].id == "__version__")
        files = ("swotflow/__init__.py", "swotflow/version.py", "swotflow/project/__init__.py",
                 "swotflow/project/lock.py", "swotflow_lite/__init__.py", "swotflow_lite/update_boot.py",
                 "swotflow_lite/app_update.py", "swotflow_lite/enable_updates.py")
        for path in files:
            result.writestr(path, source.read(prefix + path))
        result.writestr("__main__.py", "from swotflow_lite.enable_updates import main\nraise SystemExit(main())\n")
        result.writestr("launcher-main.py", source.read(prefix + "swotflow_lite/__main__.py"))
        result.writestr("release.json", json.dumps(dict(
            version=version, commit=commit, tree_sha=git("rev-parse", commit + "^{tree}").decode().strip(),
            tree=tree, truncated=False)))
        result.writestr("release.zip", archive)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    options = parser.parse_args()
    build(Path(__file__).resolve().parents[1], options.output)
