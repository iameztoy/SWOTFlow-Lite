"""Build the one-time updater from canonical Git blobs, independent of checkout line endings."""
import argparse
import ast
import io
import json
from pathlib import Path
import subprocess
from zipfile import ZipFile, ZIP_DEFLATED


def source_archive(repo: Path, prefix: str, tree: list[dict]) -> bytes:
    # git archive can convert text to CRLF on Windows even though the published
    # Git blob hashes describe LF. Request the exact committed bytes in one call.
    requested = "".join(entry["sha"] + "\n" for entry in tree).encode("ascii")
    objects = io.BytesIO(subprocess.check_output(["git", "cat-file", "--batch"], cwd=repo, input=requested))
    result = io.BytesIO()
    with ZipFile(result, "w", ZIP_DEFLATED) as bundle:
        for entry in tree:
            expected = f"{entry['sha']} blob {entry['size']}\n".encode("ascii")
            if objects.readline() != expected:
                raise ValueError(f"Unexpected Git object for {entry['path']}.")
            data = objects.read(entry["size"])
            if len(data) != entry["size"] or objects.read(1) != b"\n":
                raise ValueError(f"Incomplete Git object for {entry['path']}.")
            bundle.writestr(prefix + entry["path"], data)
    return result.getvalue()


def build(repo: Path, output: Path, revision="HEAD") -> None:
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo)
    commit = git("rev-parse", "--verify", revision + "^{commit}").decode().strip()
    prefix = f"SWOTFlow-Lite-{commit}/"
    tree = []
    for row in git("ls-tree", "-r", "-l", "-z", commit).decode().split("\0"):
        if row:
            meta, path = row.split("\t", 1)
            mode, kind, sha, size = meta.split()
            tree.append(dict(path=path, mode=mode, type=kind, sha=sha, size=int(size)))
    archive = source_archive(repo, prefix, tree)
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
