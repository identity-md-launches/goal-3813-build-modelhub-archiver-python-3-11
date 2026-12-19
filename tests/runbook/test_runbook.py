"""README.md runbook against the code it documents. Standard library only.

These tests read files and parse Python sources; they import only the archiver's
configuration loader and argument parser, contact no network and spend nothing.
"""

from __future__ import annotations

import ast
import re
import shlex
import tempfile
import tomllib
import unittest
from pathlib import Path

from modelhub_archiver import app
from modelhub_archiver.core.config import ConfigError, load_config

REPO = Path(__file__).resolve().parents[2]
README = REPO / "README.md"
VALIDATION = REPO / "docs" / "validation.md"
EXAMPLE = REPO / "config" / "archiver.example.toml"
SERVICE = REPO / "deploy" / "systemd" / "modelhub-archiver.service"
TIMER = REPO / "deploy" / "systemd" / "modelhub-archiver.timer"
DOCKERFILE = REPO / "Dockerfile"
PYPROJECT = REPO / "pyproject.toml"
E2E = REPO / "scripts" / "e2e_testnet.py"
REGISTRY = REPO / "src" / "modelhub_archiver" / "publish" / "registry.py"
CLI_COMMIT = "52fa7147737b82518e279953b16fff5dee46dcd4"
CLI_SPEC = f"git+https://github.com/khaed1/claude@{CLI_COMMIT}#subdirectory=modelhub-cli"


def readme() -> str:
    return README.read_text(encoding="utf-8")


def section(title: str) -> str:
    """The README text from heading ``## title`` up to the next ``## `` heading."""
    text = readme()
    start = text.index(f"\n## {title}\n")
    end = text.find("\n## ", start + 1)
    return text[start:] if end < 0 else text[start:end]


def leaf_keys(table: dict[str, object], prefix: str = "") -> set[str]:
    keys: set[str] = set()
    for name, value in table.items():
        dotted = f"{prefix}{name}"
        if isinstance(value, dict):
            keys |= leaf_keys(value, dotted + ".")
        else:
            keys.add(dotted)
    return keys


def readme_config_keys() -> set[str]:
    rows = re.findall(r"^\| `([a-z_.]+)` \|", section("Configuration reference"), re.M)
    return set(rows)


def shell_blocks(text: str) -> list[str]:
    return re.findall(r"```sh\n(.*?)```", text, re.S)


def module_constants(path: Path) -> dict[str, ast.expr]:
    found: dict[str, ast.expr] = {}
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                found[target.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            found[node.target.id] = node.value
    return found


def e2e_models() -> list[tuple[str, str, int]]:
    """(repo, commit, selected bytes) from ``MODELS`` in scripts/e2e_testnet.py."""
    value = module_constants(E2E)["MODELS"]
    assert isinstance(value, ast.Tuple)
    models: list[tuple[str, str, int]] = []
    for call in value.elts:
        assert isinstance(call, ast.Call)
        repo, commit, size = (ast.literal_eval(arg) for arg in call.args)
        models.append((repo, commit, size))
    return models


def unit_settings(path: Path) -> dict[str, list[str]]:
    settings: dict[str, list[str]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith(("#", ";", "[")) and "=" in line:
            key, _, value = line.partition("=")
            settings.setdefault(key.strip(), []).append(value.strip())
    return settings


class ConfigurationKeys(unittest.TestCase):
    def test_readme_table_lists_exactly_the_example_keys(self) -> None:
        with EXAMPLE.open("rb") as handle:
            example = tomllib.load(handle)
        self.assertEqual(readme_config_keys(), leaf_keys(example))

    def test_example_loads_with_the_real_loader(self) -> None:
        config = load_config(EXAMPLE)
        self.assertEqual(config.filecoin.network, "calibration")
        self.assertEqual(config.chains.sepolia.relation, "BASE")

    def test_every_documented_key_is_required(self) -> None:
        lines = EXAMPLE.read_text(encoding="utf-8").splitlines()
        with tempfile.TemporaryDirectory() as tmp:
            for key in sorted(readme_config_keys()):
                table, _, leaf = key.rpartition(".")
                with self.subTest(key=key):
                    kept: list[str] = []
                    current, skipping = "", False
                    for line in lines:
                        header = re.match(r"^\[([a-z_.]+)\]", line)
                        if header:
                            current = header.group(1)
                        if skipping:
                            skipping = not line.rstrip().endswith("]")
                            continue
                        if current == table and re.match(rf"^{leaf}\s*=", line):
                            skipping = line.count("[") > line.count("]")
                            continue
                        kept.append(line)
                    path = Path(tmp, "partial.toml")
                    text = "\n".join(kept) + "\n"
                    self.assertNotIn(key, leaf_keys(tomllib.loads(text)))
                    self.assertEqual(len(leaf_keys(tomllib.loads(text))),
                                     len(readme_config_keys()) - 1)
                    path.write_text(text, encoding="utf-8")
                    with self.assertRaises(ConfigError):
                        load_config(path)

    def test_placeholders_block_send(self) -> None:
        with self.assertRaises(ConfigError):
            load_config(EXAMPLE).validate_for_send()

    def test_units_documented_for_budgets(self) -> None:
        text = section("Configuration reference")
        for key, unit in (("usdfc_per_month", "USDFC base units"), ("eth_gas_per_day", "wei"),
                          ("bytes_per_day", "bytes"), ("disk_high_water_bytes", "bytes"),
                          ("timeout_seconds", "seconds")):
            with self.subTest(key=key):
                row = next(line for line in text.splitlines() if f".{key}` |" in line)
                self.assertIn(unit, row)


class EntryPointAndPaths(unittest.TestCase):
    def test_console_entry_point(self) -> None:
        with PYPROJECT.open("rb") as handle:
            project = tomllib.load(handle)["project"]
        self.assertEqual(project["scripts"], {"modelhub-archiver": "modelhub_archiver.app:main"})
        self.assertTrue(callable(app.main))
        self.assertIn("modelhub_archiver.app:main", readme())
        self.assertIn('ENTRYPOINT ["modelhub-archiver"]', DOCKERFILE.read_text(encoding="utf-8"))

    def test_python_version_matches(self) -> None:
        with PYPROJECT.open("rb") as handle:
            self.assertEqual(tomllib.load(handle)["project"]["requires-python"], ">=3.11")
        self.assertIn("python:3.11", DOCKERFILE.read_text(encoding="utf-8"))
        self.assertIn("python3.11 -B -m venv .venv", readme())

    def test_relative_links_exist(self) -> None:
        for target in re.findall(r"\]\(([^)#]+)\)", readme()):
            if "://" in target:
                continue
            with self.subTest(target=target):
                self.assertTrue((REPO / target).exists(), target)

    def test_unit_and_script_paths_are_linked(self) -> None:
        for path in (SERVICE, TIMER, DOCKERFILE, E2E, EXAMPLE, VALIDATION):
            rel = path.relative_to(REPO).as_posix()
            with self.subTest(path=rel):
                self.assertTrue(path.is_file())
                self.assertIn(f"]({rel})", readme())

    def test_systemd_install_commands_use_the_shipped_units(self) -> None:
        text = section("systemd timer")
        for path in (SERVICE, TIMER):
            rel = path.relative_to(REPO).as_posix()
            self.assertIn(f"sudo install -m 0644 {rel} /etc/systemd/system/{path.name}", text)

    def test_service_settings_match_readme(self) -> None:
        settings = unit_settings(SERVICE)
        self.assertEqual(settings["Type"], ["oneshot"])
        self.assertEqual(settings["User"], ["modelhub-archiver"])
        exec_start = settings["ExecStart"][0]
        self.assertEqual(
            exec_start,
            "/usr/local/bin/modelhub-archiver --config /etc/modelhub-archiver/archiver.toml run --send",
        )
        self.assertIn("/usr/local/bin/modelhub-archiver", section("systemd timer"))
        self.assertEqual(settings["ReadWritePaths"], ["/var/lib/modelhub-archiver"])
        self.assertNotIn("SuccessExitStatus", settings)

    def test_timer_settings_match_readme(self) -> None:
        settings = unit_settings(TIMER)
        self.assertEqual(settings["OnCalendar"], ["*-*-* 03:00:00 UTC"])
        self.assertEqual(settings["RandomizedDelaySec"], ["900"])
        self.assertEqual(settings["Persistent"], ["true"])
        text = section("systemd timer")
        for fact in ("03:00 UTC", "900 seconds", "Persistent=true"):
            self.assertIn(fact, text)

    def test_docker_mounts_match_example_paths(self) -> None:
        config = load_config(EXAMPLE)
        text = section("Docker")
        for mount in ("src=/etc/modelhub-archiver,dst=/etc/modelhub-archiver,readonly",
                      "src=/var/lib/modelhub-archiver,dst=/var/lib/modelhub-archiver"):
            self.assertIn(mount, text)
        for path in (config.paths.data_dir, config.paths.database, config.paths.watch_dir):
            self.assertTrue(str(path).startswith("/var/lib/modelhub-archiver/"), path)
        self.assertTrue(str(config.paths.denylist).startswith("/etc/modelhub-archiver/"))
        self.assertIn("10001", DOCKERFILE.read_text(encoding="utf-8"))
        self.assertIn("10001:10001", text)


class Pins(unittest.TestCase):
    def test_cli_pin_is_identical_everywhere(self) -> None:
        self.assertIn(CLI_SPEC, readme())
        self.assertIn(f"ARG MODELHUB_CLI_REF={CLI_COMMIT}", DOCKERFILE.read_text(encoding="utf-8"))
        for commit in re.findall(r"khaed1/claude(?:/(?:tree|blob))?[@/]([0-9a-f]{7,40})", readme()):
            self.assertEqual(commit, CLI_COMMIT)

    def test_synapse_setup_matches_cli_requirement(self) -> None:
        text = readme()
        self.assertIn("npm install --prefix ./synapse @filoz/synapse-sdk@3 viem", text)
        self.assertIn("MODELHUB_SYNAPSE_DIR", text)

    def test_e2e_model_pins_exact(self) -> None:
        models = e2e_models()
        self.assertEqual(len(models), 2)
        table = section("Calibration/Sepolia e2e exercise")
        for repo, commit, size in models:
            with self.subTest(repo=repo):
                self.assertRegex(commit, r"\A[0-9a-f]{40}\Z")
                self.assertIn(f"| `{repo}` | `{commit}` | {size:,} |", table)
        total = sum(size for _, _, size in models)
        self.assertLess(total, 1_000_000_000)
        self.assertIn(f"**{total:,} bytes**", table)

    def test_e2e_exit_codes_documented(self) -> None:
        constants = module_constants(E2E)
        node = constants["EXIT_CODES"]
        assert isinstance(node, ast.Dict)
        codes: dict[str, int] = {}
        for key, value in zip(node.keys, node.values):
            assert isinstance(key, ast.Name)
            codes[ast.literal_eval(constants[key.id])] = ast.literal_eval(value)
        self.assertEqual(codes, {"failed": 1, "blocked": 5, "budget_stop": 3, "pending": 6,
                                 "completed": 0})
        table = section("Calibration/Sepolia e2e exercise")
        for code in sorted(set(codes.values()) | {2}):
            self.assertRegex(table, rf"\n\| {code} \| ")

    def test_e2e_flag_bounds_documented(self) -> None:
        constants = {name: ast.literal_eval(value) for name, value in module_constants(E2E).items()
                     if name in {"DEFAULT_RESUME_ATTEMPTS", "MAX_RESUME_ATTEMPTS",
                                 "DEFAULT_RESUME_WAIT", "MAX_RESUME_WAIT", "MIN_DISCOVERY_LIMIT"}}
        text = section("Calibration/Sepolia e2e exercise")
        self.assertIn(f"0–{constants['MAX_RESUME_ATTEMPTS']}, default "
                      f"{constants['DEFAULT_RESUME_ATTEMPTS']}", text)
        self.assertIn(f"0–{constants['MAX_RESUME_WAIT']:g}, default "
                      f"{constants['DEFAULT_RESUME_WAIT']:g}", text)
        self.assertIn(f"discovery.limit ≥ {constants['MIN_DISCOVERY_LIMIT']}", text)

    def test_gas_estimate_limits_documented(self) -> None:
        constants = module_constants(REGISTRY)
        create = ast.literal_eval(constants["DEFAULT_CREATE_GAS"])
        push = ast.literal_eval(constants["DEFAULT_PUSH_GAS"])
        text = section("Budgets and their limits")
        self.assertIn(f"{create:,} (repo create)", text)
        self.assertIn(f"{push:,} (commit push)", text)


class Commands(unittest.TestCase):
    def test_documented_archiver_commands_parse(self) -> None:
        parser = app._parser()
        commands = [line for block in shell_blocks(readme()) for line in block.splitlines()
                    if line.startswith("modelhub-archiver --config ")]
        self.assertGreaterEqual(len(commands), 10)
        for line in commands:
            with self.subTest(line=line):
                parsed = parser.parse_args(shlex.split(line)[1:])
                self.assertIn(parsed.command, {"run", "status", "report", "retry", "takedown"})

    def test_every_subcommand_documented(self) -> None:
        text = section("Commands and plan mode")
        for command in ("run", "run --send", "status", "report", "retry", "takedown"):
            self.assertIn(f"modelhub-archiver --config archiver.toml {command}", text)

    def test_archiver_exit_codes_documented(self) -> None:
        text = section("Commands and plan mode")
        for code in range(5):
            self.assertRegex(text, rf"\n\| {code} \| ")

    def test_plan_is_default_and_abbreviation_refused(self) -> None:
        parser = app._parser()
        self.assertFalse(parser.parse_args(["--config", "x", "run"]).send)
        with self.assertRaises(SystemExit):
            parser.parse_args(["--config", "x", "run", "--sen"])

    def test_live_unverified_is_stated(self) -> None:
        self.assertIn("live behaviour is unverified", readme())
        validation = VALIDATION.read_text(encoding="utf-8").casefold()
        self.assertIn("live behaviour is unverified", validation)
        for subject in ("docker build", "systemd", "live e2e"):
            self.assertIn(subject, validation)


if __name__ == "__main__":
    unittest.main()
