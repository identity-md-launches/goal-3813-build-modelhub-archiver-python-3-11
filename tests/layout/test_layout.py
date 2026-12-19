"""Layout tests: fixed configuration, packaging, deploy files and the check tool.

Fakes only: no network, no subprocess, no sleep. Files are read from the repository
or from temporary directories.
"""

from __future__ import annotations

import configparser
import importlib.util
import re
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from types import ModuleType
from typing import Any

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src"
CHECK_TOOL = REPO / "tools" / "check.py"
GOAL_CLI_REF = "52fa7147737b82518e279953b16fff5dee46dcd4"


def _load_check_tool() -> ModuleType:
    """Import tools/check.py by path without leaving bytecode behind."""
    spec = importlib.util.spec_from_file_location("layout_check_tool", CHECK_TOOL)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load tools/check.py")
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


class PyprojectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data: dict[str, Any] = tomllib.loads((REPO / "pyproject.toml").read_text("utf-8"))

    def test_project_metadata(self) -> None:
        project = self.data["project"]
        self.assertEqual(project["name"], "modelhub-archiver")
        self.assertEqual(project["requires-python"], ">=3.11")
        self.assertEqual(
            project["scripts"]["modelhub-archiver"], "modelhub_archiver.app:main"
        )
        self.assertTrue(any(dep.startswith("web3") for dep in project["dependencies"]))

    def test_src_layout(self) -> None:
        self.assertEqual(self.data["tool"]["setuptools"]["packages"]["find"]["where"], ["src"])
        self.assertIn("py.typed", self.data["tool"]["setuptools"]["package-data"]["modelhub_archiver"])

    def test_mypy_strict_with_only_two_ignored_packages(self) -> None:
        mypy = self.data["tool"]["mypy"]
        self.assertIs(mypy["strict"], True)
        self.assertEqual(mypy["mypy_path"], "src")
        ignored: set[str] = set()
        for override in mypy["overrides"]:
            if override.get("ignore_missing_imports") is True:
                ignored.update(override["module"])
        self.assertEqual(ignored, {"web3", "web3.*", "modelhub_cli", "modelhub_cli.*"})

    def test_pytest_pythonpath_is_src(self) -> None:
        self.assertEqual(self.data["tool"]["pytest"]["ini_options"]["pythonpath"], ["src"])


class ExampleConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        text = (REPO / "config" / "archiver.example.toml").read_text("utf-8")
        self.text = text
        self.config: dict[str, Any] = tomllib.loads(text)

    def test_example_parses_with_every_section(self) -> None:
        for section in (
            "discovery",
            "paths",
            "torrent",
            "seeding",
            "cli",
            "filecoin",
            "pin",
            "chains",
            "budgets",
        ):
            self.assertIn(section, self.config)
        self.assertIn("calibration", self.config["chains"])
        self.assertIn("sepolia", self.config["chains"])

    def test_discovery_filters(self) -> None:
        discovery = self.config["discovery"]
        self.assertEqual(discovery["sort"], "downloads")
        self.assertIsInstance(discovery["limit"], int)
        self.assertIsInstance(discovery["pipeline_tags"], list)
        self.assertIsInstance(discovery["min_downloads"], int)
        self.assertIsInstance(discovery["max_bytes_per_repo"], int)

    def test_paths_are_named(self) -> None:
        paths = self.config["paths"]
        for key in ("data_dir", "database", "denylist", "watch_dir"):
            self.assertIsInstance(paths[key], str)
            self.assertTrue(paths[key])

    def test_trackers_and_seeding(self) -> None:
        self.assertTrue(all(isinstance(t, str) for t in self.config["torrent"]["trackers"]))
        self.assertIsInstance(self.config["seeding"]["enabled"], bool)

    def test_filecoin_and_pin_settings(self) -> None:
        filecoin = self.config["filecoin"]
        self.assertEqual(filecoin["parallel"], 4)
        self.assertIs(filecoin["https_mirrors"], True)
        self.assertIsInstance(filecoin["fund"], bool)
        pin = self.config["pin"]
        self.assertIn(pin["provider"], ("kubo", "pinata"))
        self.assertEqual(pin["pinata_jwt_env"], "PINATA_JWT")

    def test_chain_wallet_read_and_sender_settings(self) -> None:
        for chain in ("calibration", "sepolia"):
            section = self.config["chains"][chain]
            for key in ("wallet_rpc_url", "read_rpc_url", "sender_address"):
                self.assertIsInstance(section[key], str, f"{chain}.{key}")
                self.assertTrue(section[key].startswith("REPLACE-"), f"{chain}.{key}")
        self.assertIn("registry_address", self.config["chains"]["sepolia"])
        self.assertEqual(self.config["chains"]["sepolia"]["relation"], "BASE")

    def test_budgets_are_positive_integers_in_base_units(self) -> None:
        budgets = self.config["budgets"]
        for key in (
            "usdfc_per_month",
            "eth_gas_per_day",
            "bytes_per_day",
            "disk_high_water_bytes",
        ):
            value = budgets[key]
            self.assertIs(type(value), int, key)
            self.assertGreater(value, 0, key)

    def test_no_private_key_material(self) -> None:
        self.assertIsNone(re.search(r"0x[0-9a-fA-F]{64}", self.text))
        lowered = self.text.lower()
        self.assertNotIn("private_key", lowered)
        self.assertNotIn("privatekey", lowered)
        self.assertNotIn("mnemonic", lowered)


class DeployFileTests(unittest.TestCase):
    def test_dockerfile_pins_python_node_and_cli(self) -> None:
        text = (REPO / "Dockerfile").read_text("utf-8")
        self.assertIn("python:3.11", text)
        self.assertIn("node:20", text)
        self.assertIn(f"MODELHUB_CLI_REF={GOAL_CLI_REF}", text)
        self.assertIn("#subdirectory=modelhub-cli", text)
        self.assertRegex(text, r'ENTRYPOINT \["modelhub-archiver"\]')

    def test_dockerfile_runs_as_non_root(self) -> None:
        users = re.findall(r"^USER\s+(\S+)", (REPO / "Dockerfile").read_text("utf-8"), re.M)
        self.assertEqual(len(users), 1)
        self.assertNotIn(users[0].split(":")[0], ("root", "0"))

    def test_systemd_service_is_oneshot_run_send(self) -> None:
        parser = configparser.ConfigParser(strict=False, interpolation=None)
        parser.read(REPO / "deploy" / "systemd" / "modelhub-archiver.service", encoding="utf-8")
        self.assertEqual(parser["Service"]["Type"], "oneshot")
        exec_start = parser["Service"]["ExecStart"]
        self.assertRegex(exec_start, r"modelhub-archiver --config \S+ run --send$")

    def test_systemd_timer_fires_the_service(self) -> None:
        parser = configparser.ConfigParser(strict=False, interpolation=None)
        parser.read(REPO / "deploy" / "systemd" / "modelhub-archiver.timer", encoding="utf-8")
        self.assertTrue(parser["Timer"]["OnCalendar"])
        self.assertEqual(parser["Timer"]["Unit"], "modelhub-archiver.service")
        self.assertEqual(parser["Install"]["WantedBy"], "timers.target")


class IgnoreFileTests(unittest.TestCase):
    def _lines(self, name: str) -> set[str]:
        return {
            line.strip()
            for line in (REPO / name).read_text("utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }

    def test_gitignore_covers_caches_and_state(self) -> None:
        lines = self._lines(".gitignore")
        for pattern in ("__pycache__/", "*.pyc", ".mypy_cache/", ".pytest_cache/", "build/", "dist/", "*.sqlite3"):
            # "*.py[cod]" covers *.pyc, *.pyo and *.pyd-style caches.
            pattern = "*.py[cod]" if pattern == "*.pyc" else pattern
            self.assertIn(pattern, lines)

    def test_dockerignore_keeps_out_git_and_caches(self) -> None:
        lines = self._lines(".dockerignore")
        for pattern in (".git", "artifacts", "__pycache__", ".venv"):
            self.assertTrue(
                any(line == pattern or line.endswith(pattern) for line in lines), pattern
            )


class PackageTests(unittest.TestCase):
    def test_package_exposes_version_and_is_typed(self) -> None:
        sys.path.insert(0, str(SRC))
        try:
            import modelhub_archiver  # noqa: PLC0415

            self.assertIsInstance(modelhub_archiver.__version__, str)
        finally:
            sys.path.remove(str(SRC))
        self.assertTrue((SRC / "modelhub_archiver" / "py.typed").is_file())


class CheckToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.check = _load_check_tool()

    def test_syntax_errors_reports_bad_file_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = root / "good.py"
            bad = root / "bad.py"
            good.write_text("x = 1\n", "utf-8")
            bad.write_text("def broken(:\n", "utf-8")
            errors = self.check.syntax_errors([good, bad], root)
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0].startswith("bad.py:"))

    def test_python_files_skips_hidden_and_generated_folders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in ("a.py", ".hidden/b.py", "__pycache__/c.py", "build/d.py", "pkg/e.py"):
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("", "utf-8")
            names = sorted(str(p.relative_to(root)) for p in self.check.python_files(root))
        self.assertEqual(names, ["a.py", "pkg/e.py"])

    def test_resolve_folders_reports_missing_and_test_less(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tests_root = Path(tmp) / "tests"
            (tests_root / "ok").mkdir(parents=True)
            (tests_root / "ok" / "test_one.py").write_text("", "utf-8")
            (tests_root / "empty").mkdir()
            folders, problems = self.check.resolve_folders(
                ["ok", "empty", "missing"], tests_root
            )
            all_folders, all_problems = self.check.resolve_folders(["all"], tests_root)
        self.assertEqual([f.name for f in folders], ["ok"])
        self.assertEqual(len(problems), 2)
        self.assertTrue(any("no test_*.py" in p for p in problems))
        self.assertTrue(any("no such folder" in p for p in problems))
        self.assertEqual([f.name for f in all_folders], ["ok"])
        self.assertEqual(len(all_problems), 1)

    def test_resolve_folders_rejects_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tests_root = Path(tmp)
            folders, problems = self.check.resolve_folders(["../x"], tests_root)
        self.assertEqual(folders, [])
        self.assertEqual(len(problems), 1)

    def test_layout_folder_has_tests(self) -> None:
        folders, problems = self.check.resolve_folders(["layout"], REPO / "tests")
        self.assertEqual(problems, [])
        self.assertEqual([f.name for f in folders], ["layout"])


if __name__ == "__main__":
    unittest.main()
