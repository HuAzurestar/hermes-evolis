"""Run from the repository root with Python + Playwright + Dashboard dependencies.

python scripts/train_v10_snapshot.py /path/to/quiet/storage.sqlite3 /tmp/new-private-report
Use --check-only to validate a snapshot without Chromium or listening sockets.
By default Vite builds into a private temporary directory. --bundle accepts a
prebuilt Dashboard. Set TRAIN_CHROMIUM to an explicit Chromium executable if needed.
Reports include private UI screenshots. Do not publish or commit them.
"""

import argparse
import hashlib
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from evolis.core.config.environment import process_environment  # noqa: E402

__all__ = ["freeze", "main"]

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "web/src/pages/train/tests/snapshot_browser.py"


def fingerprint(path):
    with path.open("rb") as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1048576), b""):
            digest.update(chunk)
        return digest.hexdigest()


def quiet(path):
    for suffix in ("-wal", "-journal"):
        sibling = path.with_name(path.name + suffix)
        if sibling.exists() and sibling.stat().st_size:
            raise ValueError("Supply a standalone SQLite backup without pending WAL or journal data")


def freeze(source, dest):
    # Never open the source through SQLite. Even mode=ro can touch shared memory.
    quiet(source)
    digest = fingerprint(source)
    with dest.open("xb") as stream, source.open("rb") as data:
        shutil.copyfileobj(data, stream)
    quiet(source)
    if digest != fingerprint(dest) or digest != fingerprint(source):
        raise ValueError("Source changed during copy")
    with closing(sqlite3.connect(dest.as_uri() + "?immutable=1", uri=True)) as db:
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Invalid SQLite snapshot")
        if not db.execute("SELECT count(*) FROM run_state").fetchone()[0]:
            raise ValueError("Expected real Run data")
    runs = source.parent / "runs"
    if runs.is_symlink() or not runs.is_dir():
        raise ValueError("Expected sibling runs directory")
    for item in runs.glob("*/run.json"):
        if not re.fullmatch("[0-9a-f]{32}", item.parent.name) or item.resolve() != item:
            continue
        folder = dest.parent / "runs" / item.parent.name
        folder.mkdir(parents=True)
        shutil.copyfile(item, folder / "run.json")
    return digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    source = args.database.resolve(strict=True)
    output = args.output.resolve()
    if output.is_relative_to(source.parent):
        parser.error("Keep output outside the source storage directory")
    output.mkdir(mode=0o700)
    environment = process_environment()
    with tempfile.TemporaryDirectory(prefix="train-v10-") as directory:
        work = Path(directory).resolve()
        digest = freeze(source, work / "snapshot.sqlite3")
        (work / "home/.hermes").mkdir(parents=True)
        (work / "tmp").mkdir()
        env = {
            "PATH": environment["PATH"],
            "HOME": str(work / "home"),
            "HERMES_HOME": str(work / "home/.hermes"),
            "TMPDIR": str(work / "tmp"),
            "PYTHONPATH": os.pathsep.join(str(ROOT / p) for p in ("src", "tests")),
        }
        for key in ("TRAIN_CHROMIUM", "PLAYWRIGHT_BROWSERS_PATH"):
            if key in environment:
                env[key] = environment[key]
        if "PLAYWRIGHT_BROWSERS_PATH" not in env:
            cache = "Library/Caches" if sys.platform == "darwin" else ".cache"
            env["PLAYWRIGHT_BROWSERS_PATH"] = str(Path.home() / cache / "ms-playwright")
        bundle = args.bundle.resolve(strict=True) if args.bundle else work / "bundle"
        if not args.check_only and not args.bundle:
            subprocess.run(  # noqa: S603 - fixed local Vite entry point
                [str(ROOT / "web/node_modules/.bin/vite"), "build", "--outDir", str(bundle)],
                check=True,
                cwd=ROOT / "web",
                env=env,
            )
        cmd = [sys.executable, "-B", str(RUNNER), str(output), str(bundle), digest]
        if args.check_only:
            cmd.append("--check-only")
        subprocess.run(cmd, cwd=work, env=env, check=True)  # noqa: S603 - local Python worker


if __name__ == "__main__":
    main()
