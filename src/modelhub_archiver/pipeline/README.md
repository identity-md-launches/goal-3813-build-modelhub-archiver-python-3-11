`modelhub_archiver.pipeline` owns run orchestration. It uses the existing ingest,
storage, publish, state, modelhub and adapter packages. It adds no dependencies.

```python
import json

from modelhub_archiver.core.config import load_config
from modelhub_archiver.pipeline import build_engine

config = load_config("archiver.toml")
with build_engine(config) as engine:
    summary = engine.run()  # discovery and HF previews only
    print(json.dumps(summary))
```

The public signatures, exported from `modelhub_archiver.pipeline`, are:

```python
build_engine(config: Config) -> Engine
build_engine_from(config: Config, ports: Ports) -> Engine

Ports(
    hub: HubClient,
    cli: CliRunner,
    chain: RegistryChain,
    clock: Clock,
    disk: Disk,
    denylist: Denylist,
    publisher: BundlePublisher | None = None,
)

Engine(
    config: Config,
    store: StateStore,
    hub: HubClient,
    cli: CliRunner,
    denylist: Denylist,
    steps: Sequence[Step],
    *,
    ledger: BudgetLedger | None = None,
    settle: Callable[[Row], tuple[Row, bool]] | None = None,
)

Engine.run(
    send: bool = False,
    limit: int | None = None,
    only: Iterable[str] | str | None = None,
) -> RunSummary
Engine.close() -> None
```

`Ports` is a frozen dataclass. Tests supply `testing.fakes` implementations;
the database and CLI output files live in temporary directories. The engine owns
the store, exposes it as `engine.store`, exposes its ledger as `engine.ledger`, and
supports the context manager protocol. Steps must persist their transitions before
returning a row. A supplied `settle` callback may reconcile receipts and return
`(row, ready_to_drive)`; it must not send transactions. The builders install the
recovery implementation automatically.

`RunSummary`, `RunLine` and `StageTiming` are `TypedDict`s, so `json.dumps(summary)`
works directly. Summary keys are `planned`, `advanced`, `done`, `skipped`, `refused`,
`blocked`, `stopped_by` and `rows`. All counts refer to revisions. `advanced` counts
rows that progressed beyond a preview during a send run; it can overlap `done` or
`blocked`. FAILED rows and pending ACTIVE rows count as `blocked`. An unchanged DONE
revision counts as `skipped`. A budget stop names the budget in `stopped_by` and
leaves the affected row ACTIVE at its last completed stage.

Each line has `repo`, `hf_commit`, `stage`, `status`, `outcome`, `advanced`,
`last_error` and `timings`. A refused or denied candidate whose real commit cannot
be resolved has `hf_commit=None`; no placeholder revision is inserted. Timings
contain `stage`, UTC `started_at`/`ended_at`, `seconds` and `outcome`. They are also
recorded as `kind="pipeline"` events under `pipeline.<stage>` so they cannot close
an outstanding CLI send intent. Do not mix the overlapping `advanced` count into
the sum of final outcomes.

`limit` limits discovery candidates, defaulting to `config.discovery.limit`.
Existing selected ACTIVE revisions resume independently of that limit; `limit=0`
resumes without discovering new candidates. `only` selects both discovery and
resume, accepts a single id or an iterable of ids, and supports full
`owner/name@<40 lowercase hex digits>` pins. An empty iterable does no work.
Repo ids are canonicalized to lowercase, and previews must contain the matching
CLI archive slug. Use the canonical id returned in state/summary when calling
`engine.store.retry(repo)`. Explicit `only` targets bypass popularity filters, as
the existing ingest API does, while retaining denylist, licence and size checks.

A run acquires the store's exclusive nonblocking lock before inspecting work. In
send mode it settles saved registry receipts before discovery. A confirmed push
finishes registration even if a crash happened before its head was recorded or
another writer subsequently moved the head. An unknown registry or Filecoin send
stays BLOCKED with its reservation held; retry cannot silently repeat that send.
Registry receipts are checked once per run. Pending receipts remain ACTIVE for
the next run, without sleeping or busy looping. Downloads use the existing Step's
reservation and verified-file resume behavior. Per-repo revisions run oldest first;
a pending ACTIVE revision defers later revisions of that repo for the current run.

Dry runs perform no receipt lookups, downloads, uploads, wallet calls, torrent
publication, cleanup or registration. They can update discovery/preview state and
denylist decisions. The real registry adapter is constructed lazily, so a plan
does not require web3 or wallet settings. `send=True` validates all wallet settings
before work begins. Configuration, lock and listing errors without an attributable
row propagate to the application. Row errors are persisted after stripping URLs,
bearer credentials and JWTs. CLI refusal stderr is sanitized before ingest records
it, without losing the final refusal line.

Cleanup happens after REGISTERED, inside the run lock and before DONE. With
seeding enabled the complete revision directory and watch-folder torrent remain.
Otherwise only the revision's managed directory is deleted, including its bundle;
sibling revisions remain. Unsafe symlinks or overlap with the database, denylist or
watch folder fail cleanup. A cleanup error leaves a FAILED, REGISTERED row; after
`store.retry(repo)`, the next send run retries cleanup without republishing.

The offline checks for this part are:

```sh
python3 -B tools/check.py pipeline
python3 -B -m pytest -p no:cacheprovider tests/pipeline
python3 -B -m mypy --strict --no-incremental --cache-dir=/dev/null src
```

The application commands, global runbook, deployment files and live two-model e2e
script belong to other batch targets. No live wallet or chain is needed for these
tests. Automatic Filecoin reconciliation is unavailable in the existing ports;
unknown sends intentionally need external reconciliation before they can proceed.
