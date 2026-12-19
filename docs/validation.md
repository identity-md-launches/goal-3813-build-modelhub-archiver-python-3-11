# Documentation delivery and validation

This documentation change updates the operator runbook against the supplied source checkout at `512635f1ae202f20673f01646e780ff770c0d799`. The batch board was read before work and again after the separately owned scenarios target landed; the source and tests checked here are those present in this checkout.

Files written:

- `README.md`: installation, all 34 configuration keys with types and explicit absence of defaults, command examples, plan/send behavior, persisted stages and recovery, budgets and their limits, takedowns, seeding/retention, blocked rows, systemd, Docker, the requester-run e2e exercise, and development checks.
- `docs/validation.md`: this delivery record.
- `artifacts/goal/batches/e03-build/items/docs/result.json`: the required separate result, left untracked.

Public names/signatures added or changed: **none**. This part changes documentation only; it defines no Python API, command, or configuration key.

## Checks performed

Validation used Python 3.13.5, pytest 9.2.0, and mypy 2.5.0. Python was invoked with `-B`; pytest caching and mypy's disk cache were disabled.

The system Python initially had no pip, pytest, or mypy. The `python3 -B -m pip --version` probe reported “No module named pip” (one unavailable-tool probe, no test failure). Tools were then installed successfully into disposable scratch space:

```sh
mkdir -p test/scratch/.docs-tools
curl -fsSL 'https://bootstrap.pypa.io/pip/pip.pyz' -o test/scratch/.docs-tools/pip.pyz
python3 -B test/scratch/.docs-tools/pip.pyz --isolated --disable-pip-version-check install --target test/scratch/.docs-tools/packages --no-compile --no-cache-dir pytest mypy
```

A standard-library copy operation copied `src`, `tests`, `config`, `deploy`, `tools`, `scripts`, and the root files required by layout tests to `test/scratch/.docs-verification/checkout`. It included no Git metadata. Tests and type checking below used that independent copy, with `PYTHONPATH="$PWD/../../.docs-tools/packages"` for pytest/mypy.

| Command / check | Location | Exit | Passed | Failed |
| --- | --- | ---: | --- | ---: |
| `python3 -B tools/check.py layout && test -s README.md` | Repository root | 0 | 24 tests; README nonempty; 78 Python files parsed | 0 |
| `python3 -B tools/check.py all` | Independent copy | 0 | 271 tests; 78 Python files parsed | 0 |
| `python3 -B -m pytest -p no:cacheprovider` | Independent copy, scratch tools on PYTHONPATH | 0 | 271 tests | 0 |
| `python3 -B -m mypy --strict --cache-dir=/dev/null src` | Independent copy, scratch tools on PYTHONPATH | 0 | 37 source files, no issues | 0 |
| `python3 -B -` (inline standard-library README audit) | Repository root | 0 | 34 config keys/default declarations; 14 archiver argument lists; 2 e2e argument lists; 2 pinned fixture records; 7 relative links | 0 |
| `bash -n test/scratch/.docs-shell-examples.sh` | Repository root | 0 | Syntax check of 13 extracted shell blocks | 0 |
| `PYTHONPATH=src python3 -B -m modelhub_archiver --help` | Repository root | 0 | Help lists all six documented subcommands | 0 |
| `python3 -B scripts/e2e_testnet.py --config config/archiver.example.toml` | Repository root | 0 | No-network plan prints the two expected pins and chain IDs | 0 |
| `git diff --check` | Repository root | 0 | Whitespace check | 0 |

The inline audit compared README table keys with every leaf in the example TOML and checked the config dataclasses for missing defaults. It parsed example arguments through the actual app/e2e parsers without executing their operations, compared e2e fixture pins/sizes, and checked local links. Config meanings, budget accounting, and recovery claims were also read against their implementations. Shell syntax checking did not execute installation, spending, or deployment examples.

There were no failing tests or type errors to repair. The earlier holder's Python-version failure did not occur here. Source inspection used read-only `rg`, `cat`, `sed`, and Git queries; the board and pinned CLI documents were fetched for reference. No service code or deployment/configuration files were changed.

## Limits and remaining work

All requested runbook topics are covered. The following limits are explicit rather than filled in with invented behavior:

- The code has no command to reconcile a Filecoin send without an outcome or a registry intent without a saved hash. Generic retry blocks it again. The runbook explains this gap, preserves reservations/evidence, and does not offer unsafe database edits. Implementing reconciliation belongs to the service owners.
- The current Filecoin step ignores the parallel/mirror config values and fixes them to four/true; the Calibration read RPC is required but unused. USDFC accounting books requested deposits, and byte accounting counts logical downloads. These are documented as current behavior.
- The live e2e exercise was **not run by the authors**. Only its offline plan and fake-based tests ran. Live uploads, wallet signing, retrieval, Docker builds, and systemd deployment were not exercised by this documentation task.
- The request for verification copies physically outside the repository could not be met within the writable sandbox: permitted locations are inside the checkout. Independent source/tool copies were therefore kept in the explicitly permitted `test/scratch/` area. They are disposable and not submitted.
- The 271-test count applies to tests present in the supplied checkout, not to the separately landed scenarios files that were absent here. No other worker's files were imported or modified.
