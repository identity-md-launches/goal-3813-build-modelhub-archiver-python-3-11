#!/usr/bin/env python3
"""Layout check for modelhub-archiver. Standard library only.

    python3 -B tools/check.py NAME...

NAME is a folder under tests/ whose unittest files are test_*.py; "all" names every
folder under tests/. Exit 0 only when every .py file in the repository parses, every
named folder has tests, and all of those tests pass. Writes no bytecode.
"""

from __future__ import annotations

import ast
import os
import shutil
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

MIN_PYTHON: tuple[int, int] = (3, 11)
REPO: Path = Path(__file__).resolve().parent.parent
SKIPPED_DIRS: frozenset[str] = frozenset(
    {"__pycache__", "build", "dist", "node_modules", "lib", "artifacts"}
)


def ensure_python() -> None:
    """Re-run this script under a newer python3.x on PATH when the current one is older."""
    if sys.version_info[:2] >= MIN_PYTHON:
        return
    for minor in range(20, MIN_PYTHON[1] - 1, -1):
        candidate = shutil.which(f"python3.{minor}")
        if candidate is not None:
            os.execv(
                candidate,
                [candidate, "-B", str(Path(__file__).resolve()), *sys.argv[1:]],
            )
    sys.exit("tools/check.py needs Python 3.11 or newer; no python3.11+ found on PATH")


def python_files(root: Path) -> list[Path]:
    """Every .py file under root, skipping hidden, generated and vendored folders."""
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not d.startswith(".")
            and d not in SKIPPED_DIRS
            and not d.endswith(".egg-info")
        )
        found.extend(Path(dirpath, name) for name in sorted(filenames) if name.endswith(".py"))
    return found


def syntax_errors(files: list[Path], root: Path) -> list[str]:
    """Parse each file without compiling it to bytecode; return one line per failure."""
    errors: list[str] = []
    for path in files:
        try:
            ast.parse(path.read_bytes(), filename=str(path))
        except (SyntaxError, ValueError) as exc:
            errors.append(f"{path.relative_to(root)}: {exc}")
    return errors


def resolve_folders(names: list[str], tests_root: Path) -> tuple[list[Path], list[str]]:
    """Map NAME arguments (or 'all') to test folders; report missing or test-less ones."""
    if not tests_root.is_dir():
        return [], ["tests/ is missing"]
    problems: list[str] = []
    if "all" in names:
        candidates = sorted(
            p for p in tests_root.iterdir() if p.is_dir() and not p.name.startswith((".", "_"))
        )
        if not candidates:
            problems.append("tests/ has no folders")
    else:
        candidates = []
        for name in names:
            if name in ("", ".", "..") or "/" in name or "\\" in name:
                problems.append(f"{name!r}: not a folder name under tests/")
                continue
            folder = tests_root / name
            if folder.is_dir():
                candidates.append(folder)
            else:
                problems.append(f"tests/{name}: no such folder")
    folders: list[Path] = []
    for folder in candidates:
        if any(folder.glob("test_*.py")):
            folders.append(folder)
        else:
            problems.append(f"tests/{folder.name}: no test_*.py files")
    return folders, problems


def run_folders(folders: list[Path]) -> bool:
    """Run unittest discovery in each folder; True only if at least one test ran and all passed."""
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for folder in folders:
        suite.addTests(
            loader.discover(
                start_dir=str(folder), pattern="test_*.py", top_level_dir=str(REPO)
            )
        )
    if suite.countTestCases() == 0:
        print("no tests were discovered", file=sys.stderr)
        return False
    result = unittest.TextTestRunner(verbosity=2, stream=sys.stdout).run(suite)
    return result.wasSuccessful()


def main(argv: list[str]) -> int:
    ensure_python()
    if not argv:
        print("usage: python3 -B tools/check.py NAME... | all", file=sys.stderr)
        return 2
    sys.path[:0] = [str(REPO / "src"), str(REPO)]
    files = python_files(REPO)
    problems = syntax_errors(files, REPO)
    print(f"parsed {len(files)} python files; {len(problems)} failed to parse")
    folders, folder_problems = resolve_folders(argv, REPO / "tests")
    problems.extend(folder_problems)
    if problems:
        for line in problems:
            print(f"check problem: {line}", file=sys.stderr)
        print("check FAIL")
        return 1
    ok = run_folders(folders)
    print(f"check {' '.join(argv)}: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
