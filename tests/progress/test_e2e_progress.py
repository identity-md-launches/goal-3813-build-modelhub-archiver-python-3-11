"""``scripts/e2e_testnet.py`` consumes durable progress and resumes only pending pins."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

from modelhub_archiver.modelhub.commands import HfBuild, HfPreview
from scripts.e2e_testnet import (
    ArchiveResult, EXIT_CODES, MODELS, TestModel, run,
)

from tests.progress.support import CREATE, PUSH, ProgressCase, e2e_config, tx

CONFIG_PATH = Path("fake.toml")


def preview(model: TestModel) -> HfPreview:
    return HfPreview(
        repo=model.repo, revision=model.commit, commit=model.commit, license="apache-2.0",
        gated=False, slug="archive/" + model.repo,
        source="https://huggingface.co/" + model.repo, files=1,
        total_bytes=model.selected_bytes,
        builds=(HfBuild("main", "safetensors", 1, model.selected_bytes, None),),
    )


def report_row(model: TestModel, n: int, stage: str, status: str,
               transactions: list[dict[str, object]], **extra: object) -> dict[str, object]:
    row: dict[str, object] = {
        "repo": model.repo, "hf_commit": model.commit, "stage": stage, "status": status,
        "info_hash": f"info-{n}", "piece_cids": [f"piece-{n}"], "bundle_cid": f"bundle-{n}",
        "filecoin_txs": [tx(800 + n)], "repo_create_tx": None, "commit_push_tx": None,
        "transactions": transactions, "unresolved_intents": [],
        "stage_timings": [{"stage": "pinned", "started_at": "a", "ended_at": "b",
                           "seconds": 1.5, "outcome": "active", "proof": "ignored"}],
    }
    row.update(extra)
    return row


def done_row(model: TestModel, n: int) -> dict[str, object]:
    return report_row(model, n, "registered", "done", [
        {"stage": CREATE, "tx": tx(10 * n + 1), "status": "mined", "gas_paid_wei": 5,
         "blockNumber": 123},
        {"stage": PUSH, "tx": tx(10 * n + 2), "status": "mined", "gas_paid_wei": 7},
    ], repo_create_tx=tx(10 * n + 1), commit_push_tx=tx(10 * n + 2))


def pending_row(model: TestModel, n: int) -> dict[str, object]:
    return report_row(model, n, "pinned", "active", [
        {"stage": CREATE, "tx": tx(10 * n + 1), "status": "pending", "gas_paid_wei": None,
         "receipt": None},
    ], last_error=f"registry.create: no receipt yet for {tx(10 * n + 1)}")


def result(code: int, rows: list[dict[str, object]], stopped_by: str | None = None) -> ArchiveResult:
    timing = [{"repo": row["repo"], "hf_commit": row["hf_commit"],
               "timings": [{"stage": "registered", "seconds": 0.5, "outcome": row["status"]}]}
              for row in rows]
    # The archiver's shape: plain rows plus an additive ``progress`` section.
    plain: list[dict[str, object]] = []
    progress: list[dict[str, object]] = []
    for row in rows:
        moved = {key: row[key] for key in ("transactions", "unresolved_intents", "stage_timings")}
        plain.append({key: value for key, value in row.items() if key not in moved})
        progress.append({"repo": row["repo"], "hf_commit": row["hf_commit"], "proof": "x", **moved})
    progress.append({"repo": "owner/unrelated", "hf_commit": "9" * 40, "transactions": []})
    return ArchiveResult(code, {"stopped_by": stopped_by, "rows": timing},
                         {"rows": plain, "progress": {"rows": progress, "totals": {}}})


class E2EProgressTest(ProgressCase):
    def invoke(self, first: ArchiveResult, resumes: list[ArchiveResult],
               *extra: str) -> tuple[int, list[dict[str, Any]], list[tuple[str, ...]], list[float]]:
        previews = iter(preview(model) for model in MODELS)
        resumed: list[tuple[str, ...]] = []
        slept: list[float] = []
        queue = iter(resumes)

        def resume(path: Path, targets: tuple[str, ...]) -> ArchiveResult:
            self.assertEqual(CONFIG_PATH, path)
            resumed.append(targets)
            return next(queue)

        out = io.StringIO()
        code = run(
            ("--config", str(CONFIG_PATH), "--send", *extra),
            config_loader=lambda _: e2e_config(self.root),
            previewer=lambda _c, model: next(previews),
            archive_runner=lambda *_: first,
            chain_id=lambda url: 314159 if "cal." in url else 11155111,
            monotonic=lambda: 1.0,
            output=out,
            resume_runner=resume,
            sleep=slept.append,
        )
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        return code, lines, resumed, slept

    def test_pending_push_resumed_only_for_that_pin_then_both_done(self) -> None:
        a, b = MODELS
        first = result(0, [done_row(a, 1), pending_row(b, 2)])
        code, lines, resumed, slept = self.invoke(
            first, [result(0, [done_row(a, 1), done_row(b, 2)])], "--resume-wait", "4")
        self.assertEqual(0, code)
        self.assertEqual([(b.target,)], resumed)
        self.assertEqual([4.0], slept)
        summary = lines[-1]
        self.assertEqual("completed", summary["outcome"])
        self.assertEqual([0], summary["resumeExitCodes"])
        models = [line for line in lines if line["event"] == "model"]
        self.assertEqual(["completed", "completed"], [m["outcome"] for m in models])
        self.assertEqual(tx(22), models[1]["txHashes"]["commitPush"][0])
        self.assertEqual({"stage", "tx", "status", "gasPaidWei"}, set(models[0]["transactions"][0]))
        self.assertEqual(1.5, models[1]["persistedStages"][0]["seconds"])
        self.assertNotIn("proof", models[1]["persistedStages"][0])

    def test_timeout_prints_evidence_and_exact_resume_instruction(self) -> None:
        a, b = MODELS
        still = result(0, [done_row(a, 1), pending_row(b, 2)])
        code, lines, resumed, slept = self.invoke(still, [still, still], "--resume-attempts", "2")
        self.assertEqual(EXIT_CODES["pending"], code)
        self.assertEqual([(b.target,), (b.target,)], resumed)
        self.assertEqual(2, len(slept))
        model = [line for line in lines if line["event"] == "model"][1]
        self.assertEqual("pending", model["outcome"])
        self.assertEqual([tx(21)], [t["tx"] for t in model["transactions"]])
        self.assertEqual("bundle-2", model["bundleCID"])
        self.assertEqual("info-2", model["infoHash"])
        self.assertEqual(["piece-2"], model["pieceCIDs"])
        self.assertNotIn("repoCreate", model["txHashes"])  # never invented
        resume = [line for line in lines if line["event"] == "resume"]
        self.assertEqual(1, len(resume))
        self.assertEqual(["modelhub-archiver", "--config", "fake.toml", "run", "--send",
                          "--limit", "0", "--only", b.target], resume[0]["command"])
        self.assertEqual("pending", lines[-1]["outcome"])

    def test_zero_attempts_only_prints_instruction(self) -> None:
        a, b = MODELS
        code, lines, resumed, slept = self.invoke(
            result(0, [pending_row(a, 1), pending_row(b, 2)]), [], "--resume-attempts", "0")
        self.assertEqual(EXIT_CODES["pending"], code)
        self.assertEqual([], resumed)
        self.assertEqual([], slept)
        command = [line for line in lines if line["event"] == "resume"][0]["command"]
        self.assertEqual([a.target, b.target], command[-2:])

    def test_budget_stop_blocked_and_failed_are_distinct_and_never_resumed(self) -> None:
        a, b = MODELS
        budget = report_row(b, 2, "filecoin", "active", [])
        cases = [
            (result(3, [done_row(a, 1), budget], stopped_by="eth_gas_per_day"), "budget_stop"),
            (result(0, [done_row(a, 1), report_row(b, 2, "pinned", "blocked", [])]), "blocked"),
            (result(0, [done_row(a, 1), report_row(b, 2, "pinned", "active", [],
                                                     unresolved_intents=["registry.push"])]), "blocked"),
            (result(0, [done_row(a, 1), report_row(b, 2, "pinned", "failed", [
                {"stage": CREATE, "tx": tx(21), "status": "reverted", "gas_paid_wei": 99}])]), "failed"),
            (result(0, [pending_row(a, 1), report_row(b, 2, "pinned", "failed", [])]), "failed"),
            (result(0, [done_row(a, 1)]), "failed"),
        ]
        for first, expected in cases:
            with self.subTest(expected=expected):
                code, lines, resumed, slept = self.invoke(first, [])
                self.assertEqual(EXIT_CODES[expected], code)
                self.assertNotEqual(0, code)
                self.assertEqual([], resumed)
                self.assertEqual([], slept)
                self.assertEqual(expected, lines[-1]["outcome"])
                self.assertFalse([line for line in lines if line["event"] == "resume"])

    def test_resume_error_stops_and_keeps_instruction(self) -> None:
        a, b = MODELS
        previews = iter(preview(model) for model in MODELS)
        out = io.StringIO()

        def broken(_path: Path, _targets: tuple[str, ...]) -> ArchiveResult:
            raise OSError("archiver failed at https://sep.example/key")

        code = run(
            ("--config", "fake.toml", "--send"),
            config_loader=lambda _: e2e_config(self.root),
            previewer=lambda _c, model: next(previews),
            archive_runner=lambda *_: result(0, [done_row(a, 1), pending_row(b, 2)]),
            chain_id=lambda url: 314159 if "cal." in url else 11155111,
            monotonic=lambda: 1.0, output=out, resume_runner=broken, sleep=lambda _s: None,
        )
        self.assertEqual(EXIT_CODES["pending"], code)
        self.assertNotIn("sep.example", out.getvalue())
        events = [json.loads(line)["event"] for line in out.getvalue().splitlines()]
        self.assertEqual(1, events.count("resume_error"))
        self.assertEqual(1, events.count("resume"))
        self.assertEqual("summary", events[-1])

    def test_plan_mode_and_bounds_are_preserved(self) -> None:
        touched: list[str] = []
        out = io.StringIO()
        code = run(("--config", "fake.toml"), config_loader=lambda _: e2e_config(self.root),
                   previewer=lambda *_: touched.append("preview"),  # type: ignore[arg-type]
                   archive_runner=lambda *_: touched.append("archive"),  # type: ignore[arg-type]
                   resume_runner=lambda *_: touched.append("resume"),  # type: ignore[arg-type]
                   sleep=lambda _s: touched.append("sleep"), output=out)
        self.assertEqual(0, code)
        self.assertEqual([], touched)
        self.assertEqual("plan", json.loads(out.getvalue())["event"])
        for bad in (("--resume-attempts", "21"), ("--resume-attempts", "-1"),
                    ("--resume-wait", "601"), ("--resume-wait", "nan"), ("--resume-a", "1")):
            with self.subTest(bad=bad):
                self.assertEqual(2, run(("--config", "fake.toml", "--send", *bad),
                                        config_loader=lambda _: e2e_config(self.root),
                                        output=io.StringIO()))

    def test_real_store_report_feeds_the_script(self) -> None:
        """Durable SQLite events -> ``report`` -> the script, with no hand-built rows."""
        a, b = MODELS
        first = self.pinned(a.repo, a.commit, 1)
        second = self.pinned(b.repo, b.commit, 2)
        self.timing(first, "pinned", 3.0)
        self.sent(first, CREATE, tx(31))
        self.sent(second, CREATE, tx(41))
        self.event(second, CREATE, "mined", {"tx": tx(41), "cost": 600})
        self.sent(second, PUSH, tx(42))
        self.pinned("owner/unrelated", "9" * 40, 3)
        report, _ = self.report()
        code, lines, resumed, _slept = self.invoke(
            ArchiveResult(0, {"stopped_by": None, "rows": []}, report), [], "--resume-attempts", "0")
        self.assertEqual(EXIT_CODES["pending"], code)
        models = {line["repo"]: line for line in lines if line["event"] == "model"}
        self.assertEqual([tx(31)], [t["tx"] for t in models[a.repo]["transactions"]])
        self.assertEqual([("mined", 600), ("pending", None)],
                         [(t["status"], t["gasPaidWei"]) for t in models[b.repo]["transactions"]])
        self.assertEqual(3.0, models[a.repo]["persistedStages"][0]["seconds"])
        resume = [line for line in lines if line["event"] == "resume"][0]
        self.assertNotIn("owner/unrelated", json.dumps(resume))
