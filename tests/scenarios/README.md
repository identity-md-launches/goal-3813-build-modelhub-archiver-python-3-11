# Offline application acceptance scenarios

Run `python3 -B tools/check.py scenarios` or `python3 -B tools/check.py all`
from the checkout root. The tests use `unittest.TestCase` and also run under pytest.
They need no modelhub executable, wallet, network, signing key or third-party test
dependency when run with the repository checker.

Every operator action goes through the real `app.main(args, factory)`, including
config parsing, exit codes, stdout JSON, status text, retry and takedown. The
factory builds the real pipeline steps with `testing/fakes` ports. Each invocation
opens a new engine and SQLite connection to the same temporary database. A real
local `FileDenylist` exercises file edits across restarts. Fixtures, config and
SQLite live in a `TemporaryDirectory` under `test/scratch/` and are cleaned up.
Network connections, subprocess creation, the production CLI runner and sleeps
are guarded against accidental use.

| Class | Acceptance coverage |
| --- | --- |
| `ResumeAfterCrashScenarios` | Six committed checkpoints: discovery/preview, download, torrent, Filecoin, pin, registry. Fresh app invocation resumes without replay; outputs and costs survive. Pending receipts and interruption after a saved push hash never resend. |
| `DailyBytesBudgetScenarios` | Zero, one byte over capacity, exact-cap completion followed by a clean stop; same-day restart remains stopped; next UTC day resumes. |
| `MonthlyUsdfcBudgetScenarios` | Zero, one base unit over capacity, exact funded deposit, no extra `--fund`; another day in the same month stays stopped; next UTC month resumes. |
| `DailyGasBudgetScenarios` | Zero, one wei over capacity, exact gas cost, no excess registry send; next UTC day resumes with the previous head as parent. |
| `DiskHighWaterBudgetScenarios` | Zero, insufficient capacity, exactly occupied high-water mark, retained seed files counted; a new day does not reset physical usage; freeing space permits resume. |
| `DenylistAndTakedownScenarios` | Mixed-case denylist entries prevent previews/downloads while other models continue; edits affect pending work; persisted takedowns prevent a new revision, retry and a pending publication. |
| `PinCidVerificationScenarios` | Both Kubo and Pinata CID mismatches block without any registry read/write; a matching Pinata CID permits publication. |
| `RevisionLineageScenarios` | Canonical archive slug and BASE relation; changed HF revision gets a separate row and new commit parented to the old head; unchanged revision skips download/send. |
| `DefaultPlanModeScenarios` | Default run works without wallet configuration even at zero budgets; only previews happen; partially archived rows do not advance or lose files. |
| `LocalFileRetentionScenarios` | Seeded model files and watch-folder torrents remain; completed verified work without seeding is removed; unrelated files survive; mismatches/incomplete uploads retain data. |
| `LicenceRefusalScenarios` | Refusal in preview or download is durable, logged and never overridden; other models continue; refused rows cannot be rearmed; download reservations are released. |
| `StatusRetryReportScenarios` | Status, retry and JSON report observe one persistent database; retry resumes the failed stage; costs, IDs, UTC timestamps and totals are preserved; read commands do not call external ports. |
| `OutputRedactionScenarios` | Wallet URLs and bearer diagnostics stay out of output and stored errors; signing flags contain only wallet RPC settings; labelled API-key diagnostics have the known defect below. |

The six checkpoint tests interrupt only after committed stage and event writes.
They do not emulate a hard kill inside every filesystem or SQLite instruction.
The two receipt scenarios also cover interruption during registry confirmation.
Disk capacity is deliberately treated as physical usage, not a calendar budget.

`TranscriptCli` consumes exact argument lists and returns the pinned CLI's JSON
field names. It writes tiny fixture outputs so the real steps verify manifest
digests, copy torrents and delete revision files. The CLI itself is not copied or
reimplemented. The fake content does not claim to be a publishable model, torrent
or bundle. IDs and `.invalid` endpoints are confined to offline tests; no key is
present. The diagnostic canaries are noncredentials.

Transcripts were checked against the pinned
[HF source](https://github.com/khaed1/claude/blob/52fa7147737b82518e279953b16fff5dee46dcd4/modelhub-cli/src/modelhub_cli/hf.py),
[Filecoin source](https://github.com/khaed1/claude/blob/52fa7147737b82518e279953b16fff5dee46dcd4/modelhub-cli/src/modelhub_cli/filecoin.py),
[registry source](https://github.com/khaed1/claude/blob/52fa7147737b82518e279953b16fff5dee46dcd4/modelhub-cli/src/modelhub_cli/registry.py),
[pin manual](https://github.com/khaed1/claude/blob/52fa7147737b82518e279953b16fff5dee46dcd4/modelhub-cli/docs/pin.md)
and [manual archive run](https://github.com/khaed1/claude/blob/52fa7147737b82518e279953b16fff5dee46dcd4/imd/hf-archive/README.md).

## Harness names

No production API is added. Reusable test names in `tests.scenarios.support`:

```python
Invocation(code: int, stdout: str, stderr: str)
Invocation.json(self) -> dict[str, object]
TranscriptCli()
TranscriptCli.expect(self, args: Sequence[str], result: CliResult | BaseException) -> None
TranscriptCli.run(self, args: Sequence[str], timeout: int) -> CliResult
MovingClock()  # set .instant to an aware UTC datetime
MovingClock.now(self) -> datetime
AvailableDisk.free_bytes(self, path: Path) -> int
Crash(BaseException)
preview(repo: str = REPO, commit: str = A, size: int = SIZE) -> dict[str, object]
filecoin_plan() -> dict[str, object]
ScenarioCase(TestCase)
ScenarioCase.invoke(self, *args: str) -> Invocation
ScenarioCase.run_send(self, *repos: str) -> Invocation
ScenarioCase.report(self) -> dict[str, object]
ScenarioCase.row(self, repo: str = REPO, commit: str = A) -> dict[str, object]
ScenarioCase.root(self, repo: str = REPO, commit: str = A) -> Path
ScenarioCase.events(self, repo: str = REPO, commit: str = A) -> list[Event]
ScenarioCase.args(self, *prefix: str) -> list[tuple[str, ...]]
ScenarioCase.set_budget(self, name: str, cap: int) -> None
ScenarioCase.budget(self, name: str) -> dict[str, object]
ScenarioCase.script(self, repo: str = REPO, commit: str = A, *, existing: bool = False,
                    parent: str = ZERO_BYTES32, head: str = HEAD1, tx: str = PUSH_TX,
                    cid: str = CID, returned: str | None = None, registry: bool = True,
                    deposit: int | None = None) -> None
```

The granular `queue_*` methods in `support.py` script individual stages without
fabricating database state. All `test_*` methods take only `self` and return `None`.
The class names above identify the discovered test groups.

## Expected failure owned by another part

`OutputRedactionScenarios.test_labelled_api_key_diagnostic_is_not_exposed_in_any_output`
is marked `unittest.expectedFailure`. `src/modelhub_archiver/pipeline/_redact.py:13`
only masks URLs, Bearer tokens and compact JWTs. CLI stderr containing a labelled
`api_key=` value reaches the stored error and run/status/report output. The test
uses a noncredential canary and asserts the intended no-disclosure behavior. It
failed at `tests/scenarios/test_output.py:74` before the expected-failure marker
was added. Remove the marker when the redactor's owner fixes the behavior; an
unexpected success will fail unittest checks in the meantime.

## Validation record

All Python commands used `-B`. The check commands set `TMPDIR` to the permitted
sandbox temporary root. Pytest and mypy used a detached source copy without Git
metadata and tooling installed with `--no-compile --no-cache-dir`; neither wrote
caches into source. The sandbox only allows writes inside the checkout, so a
literal copy outside the checkout was unavailable. The detached project and
dependencies were kept separate in permitted temporary/scratch space.

| Command | Result |
| --- | --- |
| `python3 -B tools/check.py scenarios` (initial resume/budgets) | Exit 0: 21 passed, 0 failed. |
| `python3 -B tools/check.py scenarios` (all assertions initially active) | Exit 1: 42 passed, 1 failed, at the API-key assertion above. |
| `python3 -B tools/check.py all` | Exit 0: 307 passed, 0 unexpected failures, 1 expected failure (308 total). |
| `python3 -B -m pytest -q -p no:cacheprovider tests` (detached copy) | Exit 0: 307 passed, 0 failed, 1 xfailed; 169 subtests passed. |
| `python3 -B -m mypy --strict --no-incremental --cache-dir=/dev/null src` (detached copy) | Exit 0: 37 source files checked, 0 errors. |

Validation used Python 3.13.5, pytest 9.2.0 and mypy 2.5.0. No production files were
changed to accommodate the tests. The required result JSON records the final
root check and any later checks.
