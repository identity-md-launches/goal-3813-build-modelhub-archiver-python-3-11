# Developer validation

This file explains how to reproduce the offline checks on modelhub-archiver and records what they showed when the runbook in [README.md](../README.md) was last checked. It replaces the earlier delivery notes, whose 271-test record came from an older tree and left out later scenarios.

## What was checked, and what was not

| Kind | Status |
| --- | --- |
| Static and offline checks: syntax parse, unittest/pytest suites with fakes for HF, the CLI, chains and pin providers, `mypy --strict` | **Run, passing** (see results) |
| README against code (`tests/runbook`): config keys, entry point, unit, script and Docker paths, CLI pin, e2e model pins, exit codes, gas estimate limits, documented commands parsed by the real parser | **Run, passing** |
| `scripts/e2e_testnet.py` plan mode (no `--send`, no network) | **Run, passing** |
| `docker build` / `docker run` | **Not run.** No `docker` binary is installed in the validation environment. The Dockerfile was only read and its paths and pins compared. |
| systemd unit/timer installation and execution | **Not run.** The units were parsed as text by `tests/runbook`. `systemd-analyze calendar '*-*-* 03:00:00 UTC'` accepted the timer expression (exit 0, next elapse 03:00 UTC). `systemd-analyze verify` on copies of both units exited 1 with `Failed to setup working directory: Read-only file system` (a sandbox limit, not a unit error), so unit verification is unconfirmed. No unit was installed and no timer fired. |
| Live e2e on Calibration and Sepolia (`--send`) | **Not run; live behaviour is unverified.** It needs the requester's wallet RPCs, accounts and funds. No live HF download, Filecoin upload, pin or registry transaction has been made by this validation. |
| Installing the Synapse bridge (`npm install @filoz/synapse-sdk@3 viem`) | **Not run.** The requirement was confirmed in the pinned CLI source (`modelhub_cli/filecoin.py`). |

## Environment used

- Python 3.11.18. `tools/check.py` ran with the system `python3.11`, with no third-party packages.
- A disposable virtual environment in `test/scratch/venv` (not submitted) held:
  - `web3` 7.16.0
  - pytest 9.2.0
  - mypy 2.5.0
  - modelhub-cli 0.1.0, installed from `git+https://github.com/khaed1/claude@52fa7147737b82518e279953b16fff5dee46dcd4#subdirectory=modelhub-cli`
  - this project, installed with `pip install -e . --no-deps`
- Node v24 was present but no test uses it.

## Reproduce

From a clean checkout:

```sh
python3.11 -B -m venv test/scratch/venv
test/scratch/venv/bin/python -B -m pip install "web3==7.16.0" pytest mypy \
  "git+https://github.com/khaed1/claude@52fa7147737b82518e279953b16fff5dee46dcd4#subdirectory=modelhub-cli"
test/scratch/venv/bin/python -B -m pip install -e . --no-deps
python3.11 -B tools/check.py layout core state modelhub adapters ingest storage publish pipeline app scenarios e2e redaction calibration registry gas progress release runbook
python3.11 -B tools/check.py all
test/scratch/venv/bin/python -B -m pytest -q -p no:cacheprovider
test/scratch/venv/bin/python -B -m mypy --strict --cache-dir=/dev/null src scripts/e2e_testnet.py
test/scratch/venv/bin/python -B -m mypy --strict --cache-dir=/dev/null tests/runbook
test/scratch/venv/bin/modelhub-archiver --help
python3.11 -B scripts/e2e_testnet.py --config config/archiver.example.toml
python3.11 -B scripts/e2e_testnet.py --config config/archiver.example.toml --sen   # must be a usage error
git diff --check
```

`test/scratch/` is disposable. Nothing in it is committed.

## Results (2026-12-19, on the tree with the runbook change)

| Command | Exit | Result |
| --- | ---: | --- |
| `python3.11 -B tools/check.py layout … release runbook` (the target check) | 0 | 563 tests OK, all files parsed |
| `python3.11 -B tools/check.py all` | 0 | 563 tests OK; no skips, no expected failures |
| `pytest -q -p no:cacheprovider` | 0 | 563 passed, 392 subtests passed; no skips or xfails |
| `mypy --strict --cache-dir=/dev/null src scripts/e2e_testnet.py` | 0 | no issues in 40 source files |
| `mypy --strict --cache-dir=/dev/null tests/runbook` | 0 | no issues in 2 source files |
| `modelhub-archiver --help` (installed entry point) | 0 | lists `run`, `status`, `retry`, `takedown`, `report` |
| `e2e_testnet.py --config config/archiver.example.toml` | 0 | one `plan` line with both pinned models and chain ids 314159/11155111 |
| `e2e_testnet.py … --sen` | 2 | `unrecognized arguments: --sen` (abbreviation refused) |
| `bash -n` on every `sh` block of README.md | 0 | syntax only, nothing executed |
| `git diff --check` | 0 | — |
| `systemd-analyze calendar '*-*-* 03:00:00 UTC'` | 0 | valid; next elapse daily 03:00 UTC |
| `systemd-analyze verify` (unit copies in a temp dir) | 1 | `Failed to setup working directory: Read-only file system`, an environment failure; unverified |

Before this change the same tree ran 539 tests. The 24 new tests are in `tests/runbook/test_runbook.py`:

- **`ConfigurationKeys`**
  - The README key table equals the example TOML's leaf keys.
  - The example loads with the real loader.
  - Removing any one key is a `ConfigError`.
  - Placeholders block `--send`.
  - Budget and timeout units are documented.
- **`EntryPointAndPaths`**
  - Checks the `[project.scripts]` entry point and the Python 3.11 pins.
  - Checks that relative links exist, and that the unit, timer, Dockerfile, e2e script, example config and this file are linked.
  - Checks the systemd install commands.
  - Checks the service and timer settings against the README.
  - Checks Docker mounts and UID against the example paths.
- **`Pins`**
  - Checks the CLI commit in the README and Dockerfile, and the Synapse setup.
  - Checks the exact e2e `MODELS` repos, commits and byte counts, and that their total is under 1 GB.
  - Checks the e2e exit codes and flag bounds.
  - Checks the registry gas estimate limits.
- **`Commands`**
  - Every documented `modelhub-archiver --config …` line parses with the real parser.
  - Every subcommand and every archiver exit code is documented.
  - Plan mode is the default and `--sen` is refused.
  - The unverified-live statement is present.

## Failures and repairs during validation

The only failures were in the new runbook tests while they were being written; no repository code failed:

- `ast.literal_eval` could not read `EXIT_CODES`, whose keys are names. The test now resolves those names through the script's constants.
- The documented `modelhub-archiver --help` line was fed to the parser, and `--help` exits 0. Only `--config` command lines are parsed now.
- mypy reported a `sorted()` type-variable error in the test. Fixed with a typed dict.

The earlier record's "Python version failure" did not reproduce: `tools/check.py` passes on the system Python 3.11.18 without third-party packages.

## Known limitations

These are documented in the README; this validation did not change them:

- `filecoin.parallel` and `filecoin.https_mirrors` are required keys but ignored. The upload always passes `--parallel 4 --https-mirrors`.
- There is no reconciliation command for an unknown Filecoin or registry outcome. Such rows stay `blocked` and their budget holds stay open in every later window.
- Budgets bound the payer's and sender's balances, not exact spend. They cannot bound:
  - FIL gas
  - pinning-provider charges
  - continuing Filecoin rail charges
  - wallet-chosen fees above the estimate
  - other users of the same accounts
- The example TOML comment calls `bytes_per_day` "bytes uploaded"; the code counts verified downloads. The TOML is outside this change's scope.
- A clean budget stop exits 3, which the shipped systemd unit reports as a failed run unless `SuccessExitStatus=3` is added in an override.
