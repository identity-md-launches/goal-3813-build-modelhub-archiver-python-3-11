"""Exact ``--send`` consent, size preflight and sanitized failures for scripts.e2e_testnet.

Every port is a counting fake; nothing here opens a socket or starts a process.
"""

from __future__ import annotations

import contextlib
import io
import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from modelhub_archiver.core.config import Calibration, Config, Sepolia, load_config
from modelhub_archiver.modelhub.commands import CliAmbiguous, CliFailure, HfBuild, HfPreview, Refusal
from scripts import e2e_testnet
from scripts.e2e_testnet import MODELS, ArchiveResult, run

Pinned = e2e_testnet.TestModel

SENDER = "0x" + "11" * 20
REGISTRY = "0x" + "22" * 20
CAL_WALLET = "https://cal-wallet.example/secret-cal-token"
SEP_WALLET = "https://sep-wallet.example/secret-sep-token"
TOTAL = sum(model.selected_bytes for model in MODELS)
LARGEST = max(model.selected_bytes for model in MODELS)


def preview_for(model: Pinned) -> HfPreview:
    return HfPreview(
        repo=model.repo,
        revision=model.commit,
        commit=model.commit,
        license="apache-2.0",
        gated=False,
        slug="archive/" + model.repo.lower(),
        source="https://huggingface.co/" + model.repo + "/tree/" + model.commit,
        files=1,
        total_bytes=model.selected_bytes,
        builds=(HfBuild("main", "safetensors", 1, model.selected_bytes, None),),
    )


def registered_archive() -> ArchiveResult:
    rows: list[dict[str, object]] = []
    timings: list[dict[str, object]] = []
    for number, model in enumerate(MODELS, 1):
        rows.append({
            "repo": model.repo, "hf_commit": model.commit, "stage": "registered", "status": "done",
            "info_hash": f"info-{number}", "piece_cids": [f"piece-{number}"],
            "bundle_cid": f"bundle-{number}", "filecoin_txs": [f"fil-{number}"],
            "repo_create_tx": f"create-{number}", "commit_push_tx": f"push-{number}",
        })
        timings.append({
            "repo": model.repo, "hf_commit": model.commit,
            "timings": [{"stage": "downloaded", "seconds": 0.5, "outcome": "done"}],
        })
    return ArchiveResult(0, {"rows": timings}, {"rows": rows})


class Ports:
    """Counting fakes for every injectable port of ``run``."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.loads = 0
        self.chain_urls: list[str] = []
        self.previewed: list[Pinned] = []
        self.archives: list[tuple[Path, tuple[str, ...]]] = []
        self.preview_error: Exception | None = None
        self.chain_error: Exception | None = None

    def load(self, _path: str | Path) -> Config:
        self.loads += 1
        return self.config

    def chain_id(self, url: str) -> int:
        self.chain_urls.append(url)
        if self.chain_error is not None:
            raise self.chain_error
        return 314159 if url == CAL_WALLET else 11155111

    def preview(self, _config: Config, model: Pinned) -> HfPreview:
        self.previewed.append(model)
        if self.preview_error is not None:
            raise self.preview_error
        return preview_for(model)

    def archive(self, path: Path, targets: tuple[str, ...]) -> ArchiveResult:
        self.archives.append((path, targets))
        return registered_archive()

    def invoke(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = run(
                argv,
                config_loader=self.load,
                previewer=self.preview,
                archive_runner=self.archive,
                chain_id=self.chain_id,
                monotonic=lambda: 1.0,
                output=out,
            )
        return code, out.getvalue(), err.getvalue()

    @property
    def contacts(self) -> int:
        return len(self.chain_urls) + len(self.previewed) + len(self.archives)


class ExplicitSendE2ETests(TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        base = load_config(Path(__file__).resolve().parents[2] / "config/archiver.example.toml")
        self.config = replace(
            base,
            paths=replace(base.paths, data_dir=root / "data", database=root / "state.sqlite3",
                          denylist=root / "denylist", watch_dir=root / "watch"),
            chains=replace(
                base.chains,
                calibration=Calibration(CAL_WALLET, "https://cal-read.example/r", SENDER),
                sepolia=Sepolia(SEP_WALLET, "https://sep-read.example/r", SENDER, REGISTRY, "BASE"),
            ),
        )

    def ports(self, config: Config | None = None) -> Ports:
        return Ports(self.config if config is None else config)

    def test_parser_disables_abbreviation(self) -> None:
        self.assertFalse(e2e_testnet._parser().allow_abbrev)

    def test_omitted_send_prints_plan_without_contact(self) -> None:
        ports = self.ports()
        code, out, _ = ports.invoke("--config", "fake.toml")
        self.assertEqual(0, code)
        self.assertEqual("plan", json.loads(out)["event"])
        self.assertEqual(1, ports.loads)
        self.assertEqual(0, ports.contacts)

    def test_abbreviated_send_is_usage_error_without_any_port(self) -> None:
        for flag in ("--s", "--se", "--sen"):
            with self.subTest(flag=flag):
                ports = self.ports()
                code, out, err = ports.invoke("--config", "fake.toml", flag)
                self.assertEqual(2, code)
                self.assertEqual("", out)
                self.assertIn("usage:", err)
                self.assertIn(flag, err)
                self.assertNotIn("Traceback", err)
                self.assertEqual(0, ports.loads)
                self.assertEqual(0, ports.contacts)

    def test_abbreviated_config_and_invalid_send_are_rejected(self) -> None:
        cases = (
            ("--conf", "fake.toml", "--send"),
            ("--config", "fake.toml", "--send=1"),
            ("--config", "fake.toml", "--Send"),
            ("--config", "fake.toml", "--sendx"),
            ("--config", "fake.toml", "--send", "extra"),
            ("--send",),
        )
        for argv in cases:
            with self.subTest(argv=argv):
                ports = self.ports()
                code, out, err = ports.invoke(*argv)
                self.assertEqual(2, code)
                self.assertEqual("", out)
                self.assertNotIn("Traceback", err)
                self.assertEqual(0, ports.loads)
                self.assertEqual(0, ports.contacts)

    def test_exact_send_runs_both_chain_checks_both_previews_and_one_dispatch(self) -> None:
        ports = self.ports()
        code, out, _ = ports.invoke("--config", "fake.toml", "--send")
        self.assertEqual(0, code)
        self.assertEqual([CAL_WALLET, SEP_WALLET], ports.chain_urls)
        self.assertEqual(list(MODELS), ports.previewed)
        self.assertEqual([(Path("fake.toml"), tuple(model.target for model in MODELS))], ports.archives)
        summary = json.loads(out.splitlines()[-1])
        self.assertEqual("summary", summary["event"])
        self.assertTrue(summary["registered"])

    def test_discovery_limit_below_two_refused_before_contact(self) -> None:
        for limit in (0, 1):
            with self.subTest(limit=limit):
                config = replace(self.config, discovery=replace(self.config.discovery, limit=limit))
                ports = self.ports(config)
                code, out, err = ports.invoke("--config", "fake.toml", "--send")
                self.assertEqual(2, code)
                self.assertEqual("", out)
                self.assertIn("LimitError", err)
                self.assertIn("discovery.limit", err)
                self.assertEqual(0, ports.contacts)

    def test_discovery_limit_of_two_is_accepted(self) -> None:
        config = replace(self.config, discovery=replace(self.config.discovery, limit=2))
        ports = self.ports(config)
        self.assertEqual(0, ports.invoke("--config", "fake.toml", "--send")[0])
        self.assertEqual(1, len(ports.archives))

    def test_size_limits_that_cannot_hold_the_pair_are_refused_before_contact(self) -> None:
        cases: dict[str, Config] = {
            "discovery.max_bytes_per_repo": replace(
                self.config, discovery=replace(self.config.discovery, max_bytes_per_repo=LARGEST - 1)),
            "budgets.bytes_per_day": replace(
                self.config, budgets=replace(self.config.budgets, bytes_per_day=TOTAL - 1)),
            "budgets.disk_high_water_bytes": replace(
                self.config, budgets=replace(self.config.budgets, disk_high_water_bytes=TOTAL - 1)),
        }
        for field, config in cases.items():
            with self.subTest(field=field):
                ports = self.ports(config)
                code, out, err = ports.invoke("--config", "fake.toml", "--send")
                self.assertEqual(2, code)
                self.assertEqual("", out)
                self.assertIn(field, err)
                self.assertEqual(0, ports.contacts)

    def test_exact_size_limits_are_accepted(self) -> None:
        config = replace(
            self.config,
            discovery=replace(self.config.discovery, max_bytes_per_repo=LARGEST),
            budgets=replace(self.config.budgets, bytes_per_day=TOTAL, disk_high_water_bytes=TOTAL),
        )
        ports = self.ports(config)
        self.assertEqual(0, ports.invoke("--config", "fake.toml", "--send")[0])
        self.assertEqual(1, len(ports.archives))

    def test_preview_refusal_is_concise_nonzero_and_not_dispatched(self) -> None:
        ports = self.ports()
        ports.preview_error = Refusal("licence", f"licence not allowed; see {CAL_WALLET}")
        code, out, err = ports.invoke("--config", "fake.toml", "--send")
        self.assertEqual(2, code)
        self.assertEqual("", out)
        self.assertEqual(1, len(err.splitlines()))
        self.assertIn("preview refused (licence)", err)
        self.assertNotIn("Traceback", err)
        self.assertNotIn("secret-cal-token", err)
        self.assertEqual([MODELS[0]], ports.previewed)
        self.assertEqual([], ports.archives)

    def test_cli_and_transport_failures_are_sanitized_and_not_dispatched(self) -> None:
        failures: dict[str, Exception] = {
            "cli": CliFailure("hf import", 1, f"bridge error at {SEP_WALLET}\nsecond line"),
            "ambiguous": CliAmbiguous("hf import", False, True, "no result after 5 s"),
            "oserror": OSError(f"connection refused {CAL_WALLET}"),
            "timeout": TimeoutError("modelhub hf import: no result"),
            "unexpected": RuntimeError(f"boom {SEP_WALLET}"),
        }
        for name, failure in failures.items():
            with self.subTest(failure=name):
                ports = self.ports()
                ports.preview_error = failure
                code, out, err = ports.invoke("--config", "fake.toml", "--send")
                self.assertNotEqual(0, code)
                self.assertEqual("", out)
                self.assertEqual(1, len(err.splitlines()))
                self.assertTrue(err.startswith("e2e error: "))
                self.assertLessEqual(len(err), len("e2e error: ") + e2e_testnet.DIAGNOSTIC_LIMIT + 1)
                self.assertNotIn("Traceback", err)
                self.assertNotIn("secret-", err)
                self.assertEqual([], ports.archives)

    def test_chain_transport_failure_stops_before_preview(self) -> None:
        ports = self.ports()
        ports.chain_error = OSError(f"unreachable {CAL_WALLET}")
        code, out, err = ports.invoke("--config", "fake.toml", "--send")
        self.assertEqual(1, code)
        self.assertEqual("", out)
        self.assertNotIn("secret-", err)
        self.assertNotIn("Traceback", err)
        self.assertEqual([], ports.previewed)
        self.assertEqual([], ports.archives)

    def test_unresolved_placeholder_config_is_refused_before_contact(self) -> None:
        base = load_config(Path(__file__).resolve().parents[2] / "config/archiver.example.toml")
        ports = self.ports(base)
        code, _, err = ports.invoke("--config", "fake.toml", "--send")
        self.assertEqual(2, code)
        self.assertIn("placeholder", err)
        self.assertEqual(0, ports.contacts)
