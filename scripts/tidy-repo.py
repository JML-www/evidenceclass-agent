"""Consolidate one-off run artifacts so the project root stays readable.

Design rule: **move, never delete.**  Everything this script touches is output
from a past debugging session — logs, ad-hoc databases, probe scripts, stage
dumps.  They are worth keeping for provenance but not worth looking at every
day, so they go to an ``_archive/`` sibling instead of the bin.

Deliberately left alone:

* ``runs/raw-responses/``  — the runtime writes here (``EVIDENCECLASS_RAW_RESPONSE_DIR``),
  so the directory must keep its live path.
* ``runs/baseline/``       — the current reference baseline.
* ``storage/evidenceclass-local.db*`` — the live local database.
* ``.venv`` / ``node_modules`` / ``.qwen-runtime`` / ``.media-runtime`` —
  dependencies, already gitignored, and re-installing is expensive.

Usage
-----
    .venv\\Scripts\\python.exe scripts\\tidy-repo.py            # show the plan
    .venv\\Scripts\\python.exe scripts\\tidy-repo.py --apply    # do it

The dry run is the default on purpose: a tidying script that acts before you
can read the plan is a foot-gun.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from collections.abc import Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: Directories under ``runs/`` that must keep their live path.
#:
#: ``raw-responses`` is written by the runtime; ``baseline`` is the current
#: reference; ``stage-5`` is read as a default *input* by
#: ``evals/run_stage11_annotation.py`` (``runs/stage-5/real-vlm-30-fixed/...``),
#: so moving it would silently change that harness's default.  Everything else
#: under ``runs/`` is pure output and is safe to archive.
RUNS_KEEP = {"baseline", "raw-responses", "stage-5", "_archive"}

#: Database files under ``storage/`` that must keep their live path.
#:
#: Checked against the code, not guessed:
#: * ``evidenceclass-local.db`` — the local zero-dependency runtime database
#: * ``evidenceclass.db``       — ``alembic.ini`` points ``sqlalchemy.url`` here
#: * ``evidenceclass-api.db``   — the default ``DATABASE_URL`` in ``apps/api/config.py``
#:
#: Moving any of the three makes the next startup create an empty database, which
#: would look like data loss.  The one-off migration scratch files are the only
#: safe candidates.
STORAGE_KEEP = {
    "evidenceclass-local.db",
    "evidenceclass-local.db-shm",
    "evidenceclass-local.db-wal",
    "evidenceclass.db",
    "evidenceclass-api.db",
}


def _move(source: Path, target: Path, *, apply: bool) -> tuple[str, int]:
    """Move one path, returning (relative description, bytes moved)."""

    size = 0
    if source.is_dir():
        size = sum(
            item.stat().st_size for item in source.rglob("*") if item.is_file()
        )
    else:
        size = source.stat().st_size

    description = f"{source.relative_to(ROOT)} -> {target.relative_to(ROOT)}"
    if apply:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            # Never overwrite: two sessions may have produced the same name.
            suffix = 1
            while target.with_name(f"{target.name}.{suffix}").exists():
                suffix += 1
            target = target.with_name(f"{target.name}.{suffix}")
        shutil.move(str(source), str(target))
    return description, size


def plan() -> Iterable[tuple[Path, Path]]:
    """Yield (source, target) pairs for everything that should be archived."""

    runs = ROOT / "runs"

    # 1. Stray logs and text dumps sitting directly in runs/.
    if runs.is_dir():
        for entry in sorted(runs.iterdir()):
            if entry.is_file() and entry.suffix.lower() in {".log", ".txt"}:
                yield entry, runs / "_archive" / "logs" / entry.name

        # 2. One-off stage / probe directories.
        for entry in sorted(runs.iterdir()):
            if entry.is_dir() and entry.name not in RUNS_KEEP:
                yield entry, runs / "_archive" / entry.name

    # 3. Ad-hoc databases left behind by migration and walkthrough runs.
    storage = ROOT / "storage"
    if storage.is_dir():
        for entry in sorted(storage.iterdir()):
            if entry.is_file() and entry.name not in STORAGE_KEEP:
                yield entry, storage / "_archive" / entry.name

    # 4. One-off probe scripts, which belong with the other tooling.
    probes = ROOT / ".probe"
    if probes.is_dir():
        yield probes, ROOT / "scripts" / "_archive" / "probes"

    # 5. Detailed stage logs, so the project root lists only entry points.
    develop_log = ROOT / "develop_log"
    if develop_log.is_dir():
        yield develop_log, ROOT / "docs" / "devlog"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="actually move files")
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    entries = list(plan())
    if not entries:
        print("nothing to tidy")
        return 0

    total = 0
    for source, target in entries:
        description, size = _move(source, target, apply=args.apply)
        total += size
        print(f"  {description}")

    verb = "moved" if args.apply else "would move"
    print()
    print(f"{verb} {len(entries)} items, {total / 1e6:.1f} MB")
    if not args.apply:
        print("re-run with --apply to perform the moves")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
