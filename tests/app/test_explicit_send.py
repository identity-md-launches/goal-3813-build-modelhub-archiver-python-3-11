"""Exact ``--send`` consent for the operator CLI, through the real argparse parsers."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
from pathlib import Path
from unittest import TestCase, mock

from modelhub_archiver import app
from modelhub_archiver.core.config import Config, load_config

CONFIG = Path(__file__).resolve().parents[2] / "config" / "archiver.example.toml"


class CountingEngine:
    """Records every effect the CLI can ask of an engine."""

    def __init__(self) -> None:
        self.runs: list[tuple[object, int | None, object]] = []
        self.closed = 0

    def run(self, send: bool = False, limit: int | None = None, only: object = None) -> dict[str, object]:
        self.runs.append((send, limit, only))
        return {
            "planned": 0, "advanced": 0, "done": 0, "skipped": 0,
            "refused": 0, "blocked": 0, "stopped_by": None, "rows": [],
        }

    def close(self) -> None:
        self.closed += 1


class ExplicitSendTests(TestCase):
    def setUp(self) -> None:
        self.engine = CountingEngine()
        self.factory_calls = 0
        self.config_loads = 0

    def factory(self, _config: Config) -> CountingEngine:
        self.factory_calls += 1
        return self.engine

    def counting_load(self, path: str | Path) -> Config:
        self.config_loads += 1
        return load_config(path)

    def invoke(self, *argv: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(app, "load_config", self.counting_load), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = app.main(argv, self.factory)  # type: ignore[arg-type]
        return code, stdout.getvalue(), stderr.getvalue()

    def assert_no_effects(self) -> None:
        self.assertEqual(0, self.config_loads)
        self.assertEqual(0, self.factory_calls)
        self.assertEqual([], self.engine.runs)
        self.assertEqual(0, self.engine.closed)

    def test_parsers_disable_long_option_abbreviation(self) -> None:
        parser = app._parser()
        self.assertFalse(parser.allow_abbrev)
        subparsers = [
            action for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        ]
        self.assertTrue(subparsers)
        choices = subparsers[0].choices
        assert isinstance(choices, dict)
        self.assertIn("run", choices)
        for name, sub in choices.items():
            with self.subTest(subparser=name):
                self.assertFalse(sub.allow_abbrev)

    def test_omitted_send_is_a_plan(self) -> None:
        code, output, _ = self.invoke("--config", str(CONFIG), "run")
        self.assertEqual(0, code)
        self.assertEqual(0, json.loads(output)["planned"])
        self.assertEqual(1, self.config_loads)
        self.assertEqual(1, self.factory_calls)
        self.assertEqual([(False, None, None)], self.engine.runs)
        self.assertIs(False, self.engine.runs[0][0])
        self.assertEqual(1, self.engine.closed)

    def test_abbreviated_send_is_a_usage_error_without_effects(self) -> None:
        for flag in ("--s", "--se", "--sen"):
            with self.subTest(flag=flag):
                code, output, error = self.invoke("--config", str(CONFIG), "run", flag)
                self.assertEqual(2, code)
                self.assertEqual("", output)
                self.assertIn("usage:", error)
                self.assertIn(flag, error)
                self.assertNotIn("Traceback", error)
                self.assert_no_effects()

    def test_abbreviated_send_with_other_options_is_rejected(self) -> None:
        cases = (
            ("run", "--se", "--limit", "1"),
            ("run", "--limit", "1", "--sen"),
            ("run", "--only", "owner/model", "--s"),
        )
        for argv in cases:
            with self.subTest(argv=argv):
                code, _, _ = self.invoke("--config", str(CONFIG), *argv)
                self.assertEqual(2, code)
                self.assert_no_effects()

    def test_other_abbreviated_long_options_are_rejected(self) -> None:
        cases = (
            ("--conf", str(CONFIG), "run"),
            ("--config", str(CONFIG), "run", "--lim", "1"),
            ("--config", str(CONFIG), "run", "--on", "owner/model"),
        )
        for argv in cases:
            with self.subTest(argv=argv):
                code, _, error = self.invoke(*argv)
                self.assertEqual(2, code)
                self.assertIn("usage:", error)
                self.assert_no_effects()

    def test_invalid_send_spellings_are_rejected(self) -> None:
        for flag in ("--send=1", "--send=yes", "--Send", "--SEND", "--sendx", "--send-now", "-send", "send"):
            with self.subTest(flag=flag):
                code, output, error = self.invoke("--config", str(CONFIG), "run", flag)
                self.assertEqual(2, code)
                self.assertEqual("", output)
                self.assertNotIn("Traceback", error)
                self.assert_no_effects()

    def test_send_before_subcommand_is_rejected(self) -> None:
        code, _, _ = self.invoke("--config", str(CONFIG), "--send", "run")
        self.assertEqual(2, code)
        self.assert_no_effects()

    def test_exact_send_reaches_engine_once(self) -> None:
        code, output, _ = self.invoke("--config", str(CONFIG), "run", "--send")
        self.assertEqual(0, code)
        self.assertEqual(0, json.loads(output)["planned"])
        self.assertEqual(1, self.config_loads)
        self.assertEqual(1, self.factory_calls)
        self.assertEqual([(True, None, None)], self.engine.runs)
        self.assertEqual(1, self.engine.closed)

    def test_exact_send_with_selection_and_equals_config(self) -> None:
        code, _, _ = self.invoke(f"--config={CONFIG}", "run", "--limit", "2", "--send", "--only", "owner/model")
        self.assertEqual(0, code)
        self.assertEqual([(True, 2, ["owner/model"])], self.engine.runs)

    def test_other_commands_still_parse(self) -> None:
        for argv in (("status",), ("report",)):
            with self.subTest(argv=argv):
                parsed = app._parser().parse_args(("--config", str(CONFIG), *argv))
                self.assertEqual(argv[0], parsed.command)
        parsed = app._parser().parse_args(("--config", str(CONFIG), "retry", "owner/model"))
        self.assertEqual("owner/model", parsed.repo)
