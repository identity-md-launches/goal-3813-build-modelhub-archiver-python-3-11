"""No-network, no-subprocess tests for scripts.e2e_testnet."""

from __future__ import annotations

import io
import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from modelhub_archiver.core.config import Calibration, Sepolia, load_config
from modelhub_archiver.modelhub.commands import HfBuild, HfPreview
from scripts.e2e_testnet import ArchiveResult, MODELS, PreflightError, run, validate_previews


SENDER = "0x" + "11" * 20
REGISTRY = "0x" + "22" * 20


def preview_for(index: int = 0) -> HfPreview:
    model = MODELS[index]
    return HfPreview(
        repo=model.repo,
        revision=model.commit,
        commit=model.commit,
        license="apache-2.0",
        gated=False,
        slug="archive/" + model.repo,
        source="https://huggingface.co/" + model.repo + "/tree/" + model.commit,
        files=1,
        total_bytes=model.selected_bytes,
        builds=(HfBuild("main", "safetensors", 1, model.selected_bytes, None),),
    )


class E2ETestnetCase(TestCase):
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
                calibration=Calibration("https://cal.example", "https://cal-read.example", SENDER),
                sepolia=Sepolia("https://sep.example", "https://sep-read.example", SENDER, REGISTRY, "BASE"),
            ),
        )

    def test_preflight_failures(self) -> None:
        cases = {
            "commit": replace(preview_for(), commit="0" * 40),
            "gated": replace(preview_for(), gated=True),
            "license": replace(preview_for(), license="mit"),
            "size": replace(preview_for(), total_bytes=MODELS[0].selected_bytes - 1),
            "piece": replace(preview_for(), builds=(HfBuild("main", "files", 1, 126, None),)),
        }
        for name, bad in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(PreflightError):
                    validate_previews(((MODELS[0], bad), (MODELS[1], preview_for(1))))

    def test_plan_mode_does_not_contact_ports(self) -> None:
        out = io.StringIO()
        calls: list[str] = []

        def previewer(*_args: object) -> HfPreview:
            calls.append("preview")
            return preview_for()

        result = run(
            ("--config", "unused.toml"),
            config_loader=lambda _: self.config,
            previewer=previewer,  # type: ignore[arg-type]
            chain_id=lambda _: (_ for _ in ()).throw(AssertionError("chain called")),
            archive_runner=lambda *_: (_ for _ in ()).throw(AssertionError("archive called")),
            output=out,
        )
        self.assertEqual(0, result)
        self.assertEqual([], calls)
        plan = json.loads(out.getvalue())
        self.assertEqual("plan", plan["event"])
        self.assertTrue(plan["sendRequired"])
        self.assertEqual([model.repo for model in MODELS], [item["repo"] for item in plan["models"]])

    def test_send_preflight_failure_stops_before_archiver(self) -> None:
        previews = iter((replace(preview_for(), gated=True), preview_for(1)))
        calls: list[str] = []
        result = run(
            ("--config", "fake.toml", "--send"),
            config_loader=lambda _: self.config,
            previewer=lambda *_: next(previews),  # type: ignore[arg-type]
            archive_runner=lambda *_: calls.append("archive") or ArchiveResult(0, {}, {}),
            chain_id=lambda url: 314159 if "cal." in url else 11155111,
            output=io.StringIO(),
        )
        self.assertEqual(2, result)
        self.assertEqual([], calls)

    def test_wrong_chain_stops_before_preflight(self) -> None:
        calls: list[str] = []
        result = run(
            ("--config", "fake.toml", "--send"),
            config_loader=lambda _: self.config,
            previewer=lambda *_: calls.append("preview") or preview_for(),  # type: ignore[arg-type]
            archive_runner=lambda *_: ArchiveResult(0, {}, {}),
            chain_id=lambda _: 1,
            output=io.StringIO(),
        )
        self.assertEqual(2, result)
        self.assertEqual([], calls)

    def test_full_fake_run_prints_identifiers_transactions_and_timings(self) -> None:
        previews = iter((preview_for(), preview_for(1)))
        expected_targets = tuple(model.target for model in MODELS)
        rows: list[dict[str, object]] = []
        timing_rows: list[dict[str, object]] = []
        for number, model in enumerate(MODELS, 1):
            rows.append({
                "repo": model.repo,
                "hf_commit": model.commit,
                "stage": "registered",
                "status": "done",
                "info_hash": f"info-{number}",
                "piece_cids": [f"piece-{number}"],
                "bundle_cid": f"bundle-{number}",
                "filecoin_txs": [f"filecoin-{number}"],
                "repo_create_tx": f"create-{number}",
                "commit_push_tx": f"push-{number}",
            })
            timing_rows.append({
                "repo": model.repo,
                "hf_commit": model.commit,
                "timings": [{"stage": "downloaded", "seconds": number / 2, "outcome": "done"}],
            })

        def archive(path: Path, targets: tuple[str, ...]) -> ArchiveResult:
            self.assertEqual(Path("fake.toml"), path)
            self.assertEqual(expected_targets, targets)
            return ArchiveResult(0, {"rows": timing_rows}, {"rows": rows})

        ticks = iter((10.0, 10.25, 20.0, 20.75))
        out = io.StringIO()
        result = run(
            ("--config", "fake.toml", "--send"),
            config_loader=lambda _: self.config,
            previewer=lambda *_: next(previews),  # type: ignore[arg-type]
            archive_runner=archive,
            chain_id=lambda url: 314159 if "cal." in url else 11155111,
            monotonic=lambda: next(ticks),
            output=out,
        )
        self.assertEqual(0, result)
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        models = [line for line in lines if line["event"] == "model"]
        self.assertEqual(2, len(models))
        self.assertEqual("info-1", models[0]["infoHash"])
        self.assertEqual(["piece-2"], models[1]["pieceCIDs"])
        self.assertEqual("bundle-2", models[1]["bundleCID"])
        self.assertEqual("push-1", models[0]["txHashes"]["commitPush"][0])
        stages = [line for line in lines if line["event"] == "stage"]
        self.assertEqual(4, len(stages))
        self.assertTrue(all(isinstance(line["seconds"], (int, float)) for line in stages))
        summary = lines[-1]
        self.assertEqual("summary", summary["event"])
        self.assertTrue(summary["registered"])

    def test_unregistered_model_returns_nonzero_after_full_transcript(self) -> None:
        previews = iter((preview_for(), preview_for(1)))
        out = io.StringIO()
        archive = ArchiveResult(0, {"rows": []}, {"rows": []})
        result = run(
            ("--config", "fake.toml", "--send"),
            config_loader=lambda _: self.config,
            previewer=lambda *_: next(previews),  # type: ignore[arg-type]
            archive_runner=lambda *_: archive,
            chain_id=lambda url: 314159 if "cal." in url else 11155111,
            monotonic=lambda: 1.0,
            output=out,
        )
        self.assertEqual(1, result)
        self.assertFalse(json.loads(out.getvalue().splitlines()[-1])["registered"])
