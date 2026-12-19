import json
import subprocess
from unittest import TestCase

from modelhub_archiver.core.ports import CliResult
from modelhub_archiver.modelhub.runner import (
    REDACTED, SubprocessRunner, parse_stdout, redact_args, rpc_urls,
)

RPC = "https://user:secret@wallet.example:8545/rpc?key=abc"
LOGGER = "modelhub_archiver.modelhub.runner"


class Spawn:
    """Stands in for subprocess.run: records the call and returns or raises."""

    def __init__(self, outcome=None, stdout=b"", stderr=b"", code=0):
        self.calls = []
        self.outcome = outcome
        self.stdout, self.stderr, self.code = stdout, stderr, code

    def __call__(self, argv, timeout, env):
        self.calls.append((argv, timeout, env))
        if self.outcome is not None:
            raise self.outcome
        return subprocess.CompletedProcess(argv, self.code, self.stdout, self.stderr)


class RunnerTests(TestCase):
    def test_runs_argument_list_with_timeout_and_parses_json(self):
        spawn = Spawn(stdout=json.dumps({"ok": True, "n": 1}, indent=2).encode() + b"\n",
                      stderr=b"README.md (10 bytes)\n")
        runner = SubprocessRunner("modelhub", spawn=spawn)
        result = runner.run(["hf", "import", "a/b; rm -rf /"], 30)
        self.assertEqual(result, CliResult(0, {"ok": True, "n": 1}, "README.md (10 bytes)\n"))
        argv, timeout, env = spawn.calls[0]
        self.assertEqual(argv, ["modelhub", "hf", "import", "a/b; rm -rf /"])
        self.assertIsInstance(argv, list)
        self.assertEqual(timeout, 30.0)
        self.assertIsNone(env)

    def test_command_line_is_split_without_a_shell_and_env_is_passed(self):
        spawn = Spawn()
        runner = SubprocessRunner("python3 -m modelhub_cli", env={"A": "1"}, spawn=spawn)
        runner.run(["pin"], 5)
        self.assertEqual(spawn.calls[0][0], ["python3", "-m", "modelhub_cli", "pin"])
        self.assertEqual(spawn.calls[0][2], {"A": "1"})
        spawn = Spawn()
        SubprocessRunner(["/opt/my tools/modelhub"], spawn=spawn).run([], 5)
        self.assertEqual(spawn.calls[0][0], ["/opt/my tools/modelhub"])
        with self.assertRaises(ValueError):
            SubprocessRunner("", spawn=spawn)

    def test_json_is_parsed_on_a_non_zero_exit_too(self):
        body = {"ok": False, "sent": False, "funding": {"depositUSDFCBaseUnits": "5"}}
        spawn = Spawn(stdout=json.dumps(body, indent=2, sort_keys=True).encode(),
                      stderr=b"error: needs a deposit\n", code=1)
        result = SubprocessRunner(spawn=spawn).run(["filecoin", "upload"], 9)
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(result.json, body)
        self.assertEqual(result.stderr, "error: needs a deposit\n")

    def test_missing_malformed_or_non_object_stdout_is_none(self):
        for stdout in (b"", b"  \n", b"{\"ok\": tr", b"[1, 2]", b"3", b"\"text\"",
                       b"{}\n{}", b"note\n{\"ok\": true}", b"\xff\xfe"):
            with self.subTest(stdout=stdout):
                self.assertIsNone(parse_stdout(stdout))
                result = SubprocessRunner(spawn=Spawn(stdout=stdout, code=1)).run(["x"], 1)
                self.assertEqual(result, CliResult(1, None, ""))
        self.assertEqual(parse_stdout(b"{}"), {})

    def test_timeout_raises_timeout_error_without_the_rpc_url(self):
        spawn = Spawn(outcome=subprocess.TimeoutExpired(["modelhub", "--rpc-url", RPC], 7))
        runner = SubprocessRunner(spawn=spawn)
        with self.assertLogs(LOGGER, "INFO") as logs, self.assertRaises(TimeoutError) as error:
            runner.run(["repo", "create", "--rpc-url", RPC, "--send"], 7)
        self.assertNotIn(RPC, str(error.exception))
        self.assertIn("7 s", str(error.exception))
        self.assertIsNone(error.exception.__cause__)
        self.assertNotIn("secret", "\n".join(logs.output))

    def test_start_failure_is_an_os_error_without_the_rpc_url(self):
        spawn = Spawn(outcome=FileNotFoundError(2, f"No such file {RPC}"))
        with self.assertLogs(LOGGER, "INFO") as logs, self.assertRaises(OSError) as error:
            SubprocessRunner(spawn=spawn).run(["commit", "push", f"--rpc-url={RPC}"], 7)
        self.assertNotIsInstance(error.exception, TimeoutError)
        self.assertNotIn("secret", str(error.exception))
        self.assertNotIn("secret", "\n".join(logs.output))

    def test_rpc_urls_never_reach_logs_or_stderr(self):
        read_rpc = "https://read.example/v3/project-key"
        stderr = f"error: cannot reach {RPC} or {read_rpc}\n".encode()
        spawn = Spawn(stdout=b"{\"sent\": true}", stderr=stderr, code=1)
        runner = SubprocessRunner(spawn=spawn, secrets=[read_rpc])
        args = ["repo", "create", "--slug", "archive/a/b", "--rpc-url", RPC, "--send"]
        with self.assertLogs(LOGGER, "DEBUG") as logs:
            result = runner.run(args, 60)
        text = "\n".join(logs.output)
        for secret in (RPC, "secret", "wallet.example", read_rpc):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, result.stderr)
        self.assertIn("--rpc-url", text)
        self.assertIn(REDACTED, text)
        self.assertIn("archive/a/b", text)
        self.assertEqual(result.stderr, f"error: cannot reach {REDACTED} or {REDACTED}\n")
        # The child still receives the real URL.
        self.assertEqual(spawn.calls[0][0][-2], RPC)

    def test_redaction_helpers(self):
        args = ["a", "--rpc-url", RPC, f"--rpc-url={RPC}x", "--from", "0x1", "--rpc-url"]
        self.assertEqual(
            redact_args(args),
            ["a", "--rpc-url", REDACTED, f"--rpc-url={REDACTED}", "--from", "0x1", "--rpc-url"],
        )
        self.assertEqual(rpc_urls(args), (RPC, RPC + "x"))
        self.assertEqual(args[2], RPC)

    def test_rejects_a_command_string_and_a_non_positive_timeout(self):
        runner = SubprocessRunner(spawn=Spawn())
        with self.assertRaises(TypeError):
            runner.run("hf import a/b", 5)
        with self.assertRaises(ValueError):
            runner.run(["hf"], 0)

    def test_long_stderr_keeps_its_end(self):
        spawn = Spawn(stderr=b"x" * 50_000 + b"\nerror: last\n", code=1)
        result = SubprocessRunner(spawn=spawn).run(["x"], 1)
        self.assertLessEqual(len(result.stderr), 16_000)
        self.assertTrue(result.stderr.endswith("error: last\n"))


MARKER = "RUNNER_REDACTION_MARKER"


class RunnerDiagnosticTests(TestCase):
    """Endpoint, tracker and labelled diagnostics never reach logs or returned stderr."""

    args = ["torrent", "create", "m.json", "files",
            "--tracker", f"https://tracker.invalid/announce?passkey={MARKER}",
            "--tracker", "udp://open.tracker.invalid:1337/announce",
            "--endpoint", f"https://user:{MARKER}@kubo.invalid/api/v0",
            "--api-key", MARKER, "--write-manifest", "t.json"]

    def test_endpoint_and_tracker_arguments_are_masked_in_logs_only(self):
        stderr = (f"warning: api_key={MARKER}\nAuthorization: Bearer {MARKER}\n"
                  f"error: upload failed: {{\"access_token\": \"{MARKER}\"}}\n").encode()
        spawn = Spawn(stdout=b'{"ok": true}', stderr=stderr, code=1)
        with self.assertLogs(LOGGER, "DEBUG") as logs:
            result = SubprocessRunner(spawn=spawn).run(self.args, 60)
        text = "\n".join(logs.output)
        self.assertNotIn(MARKER, text)
        self.assertNotIn(MARKER, result.stderr)
        self.assertIn("--tracker", text)
        self.assertIn("m.json", text)
        self.assertIn("error: upload failed:", result.stderr.splitlines()[-1])
        self.assertEqual(result.json, {"ok": True})
        # The child still receives every argument unchanged.
        self.assertEqual(spawn.calls[0][0][1:], self.args)

    def test_timeout_and_start_failure_paths_do_not_echo_arguments(self):
        for outcome in (subprocess.TimeoutExpired(["modelhub"], 3),
                        PermissionError(13, f"denied api_key={MARKER}")):
            with self.subTest(outcome=type(outcome).__name__):
                runner = SubprocessRunner(spawn=Spawn(outcome=outcome))
                with self.assertLogs(LOGGER, "INFO") as logs, self.assertRaises(OSError) as error:
                    runner.run(self.args, 3)
                self.assertNotIn(MARKER, str(error.exception))
                self.assertNotIn(MARKER, "\n".join(logs.output))
                self.assertIsNone(error.exception.__cause__)

    def test_identifiers_survive(self):
        tx, cid = "0x" + "ab" * 32, "bafkreiet5yke4muhclkxo224lv77imzbqmmjbhr6apd4ibzd3oshc4zyze"
        stderr = f"sent {tx} for {cid} infoHash {'c' * 40}\n".encode()
        result = SubprocessRunner(spawn=Spawn(stderr=stderr)).run(["pin"], 5)
        self.assertEqual(result.stderr, stderr.decode())
