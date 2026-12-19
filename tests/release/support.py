"""The scenario harness with the production ``SubprocessRunner`` in the CLI seat.

``tests.scenarios`` hands its ``TranscriptCli`` straight to the pipeline. Here the
pipeline gets a real ``SubprocessRunner`` (argument handling, URL scrubbing, stdout JSON
parsing, exit codes) whose ``spawn`` is a fake child process: it answers each argv from
the same exact transcript and prints the scripted JSON object on stdout, exiting with the
scripted code. No process is started, no socket is opened and nothing leaves the
machine; every value is a synthetic offline fixture, never a credential.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import replace
from unittest.mock import patch

from modelhub_archiver.modelhub.runner import SubprocessRunner

from tests.scenarios.support import ScenarioCase

# Captured before any scenario guard replaces it with a failing stub.
PRODUCTION_RUN = SubprocessRunner.run
#: A multi-word program, split like a command line exactly as in production.
PROGRAM = "python3.11 -m modelhub_cli"


class SubprocessTranscriptCase(ScenarioCase):
    """Every CLI call goes app -> real Step -> real command builder -> SubprocessRunner
    -> fake spawn -> transcript, and comes back as JSON text on stdout."""

    def setUp(self) -> None:
        super().setUp()
        # The scenario guards forbid the production runner; this harness needs it and
        # still forbids subprocess.Popen, sockets and sleeps.
        restore = patch.object(SubprocessRunner, "run", PRODUCTION_RUN)
        restore.start()
        self.addCleanup(restore.stop)
        self.program = tuple(shlex.split(PROGRAM))
        self.spawned: list[tuple[tuple[str, ...], float, Mapping[str, str] | None]] = []
        chains = self.config.chains
        self.runner = SubprocessRunner(
            PROGRAM, spawn=self.spawn,
            secrets=(chains.calibration.read_rpc_url, chains.sepolia.read_rpc_url))
        self.ports = replace(self.ports, cli=self.runner)

    def tearDown(self) -> None:
        # Nothing reached the transcript except through a spawned child.
        self.assertEqual(len(self.spawned), len(self.cli.calls))
        for argv, timeout, env in self.spawned:
            self.assertEqual(argv[:len(self.program)], self.program)
            self.assertEqual(timeout, float(self.config.cli.timeout_seconds))
            self.assertIsNone(env)
        super().tearDown()

    def spawn(self, argv: Sequence[str], timeout: float,
              env: Mapping[str, str] | None) -> "subprocess.CompletedProcess[bytes]":
        command = tuple(argv)
        self.spawned.append((command, timeout, env))
        if command[:len(self.program)] != self.program:
            raise AssertionError("spawned a program other than the modelhub CLI")
        args = list(command[len(self.program):])
        try:
            result = self.cli.run(args, int(timeout))
        except TimeoutError:
            raise subprocess.TimeoutExpired(list(argv), timeout) from None
        except OSError as exc:
            # A transport failure the CLI reports on stderr, with no JSON on stdout.
            return subprocess.CompletedProcess(list(argv), 1, b"", str(exc).encode())
        stdout = b"" if result.json is None else (json.dumps(result.json, indent=2) + "\n").encode()
        return subprocess.CompletedProcess(list(argv), result.exit_code, stdout,
                                           result.stderr.encode())

    def spawned_args(self) -> list[tuple[str, ...]]:
        """The modelhub arguments of every spawned child, in order."""
        return [argv[len(self.program):] for argv, _, _ in self.spawned]
