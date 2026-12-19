# modelhub-archiver

`modelhub-archiver` mirrors popular public Hugging Face model revisions into the non-KYC model hub. It discovers models by download count, imports and verifies a pinned revision, creates torrents, uploads shards to Filecoin **Calibration** (314159), publishes a manifest/README bundle, and registers it on **Sepolia** (11155111).

The service calls the separately installed `modelhub` program with argument lists and parses its JSON stdout. HF discovery uses HTTP; registry reads use the CLI's pinned ABI through a lazy `web3` adapter; the Pinata option uploads the CLI-built bundle directly. The CLI handles imports, torrent construction, Filecoin uploads, bundle construction, and registry writes. Its supported revision is **52fa7147737b82518e279953b16fff5dee46dcd4**.

There is no BitTorrent client, frontend, contract deployment/change, or mainnet workflow. The service accepts no blockchain private keys: both chains sign through the wallets behind their configured RPC URLs. Do not put keys or seed phrases in configuration, environment variables, images, or SQLite. RPC credentials and Pinata JWTs still need private storage.

SQLite keeps one row per `(repo, hf_commit)`. A new HF revision gets a new row and registry commit under the same lowercase `archive/<owner>/<name>` slug. An unchanged completed revision is skipped. Times and budget windows are UTC.

## Install

Use a POSIX host (the run lock uses `fcntl`), **Python 3.11** (`pyproject.toml` declares `>=3.11`; the Docker image, the systemd example and the validation in [docs/validation.md](docs/validation.md) all use 3.11), Git for the pinned pip installation, and Node.js **20 or newer** with npm (the pinned CLI refuses to send without `node` 20+). From this checkout:

```sh
python3.11 -B --version
node --version
npm --version
python3.11 -B -m venv .venv
. .venv/bin/activate
python -B -m pip install . "web3==7.16.0"
python -B -m pip install "git+https://github.com/khaed1/claude@52fa7147737b82518e279953b16fff5dee46dcd4#subdirectory=modelhub-cli"
modelhub --version
modelhub-archiver --help
```

`pip install .` installs the console entry point `modelhub-archiver` (`modelhub_archiver.app:main`, from `[project.scripts]`) and `web3>=6`, the only declared dependency. `web3==7.16.0` is the version this runbook was validated with; pinning it is recommended, not required by the project. `modelhub --version` prints `modelhub 0.1.0` for the pinned commit **52fa7147737b82518e279953b16fff5dee46dcd4**; install it from that commit only, unchanged. The archiver calls it as a subprocess and parses its JSON stdout; registry reads load the ABI packaged in `modelhub_cli/abis` from the same installation, so both must live in the same Python environment.

Install the Filecoin bridge dependencies in a separate Synapse folder and make its absolute path available to every live process:

```sh
npm install --prefix ./synapse @filoz/synapse-sdk@3 viem
export MODELHUB_SYNAPSE_DIR="$(pwd)/synapse"
```

The folder must contain `node_modules/@filoz/synapse-sdk` and `viem`. The archiver has no Synapse TOML key; its CLI subprocess inherits `MODELHUB_SYNAPSE_DIR`. These requirements come from the [pinned CLI Filecoin documentation](https://github.com/khaed1/claude/blob/52fa7147737b82518e279953b16fff5dee46dcd4/modelhub-cli/docs/filecoin.md).

For an initial local plan, copy the example and create an empty denylist without truncating an existing one:

```sh
cp -n config/archiver.example.toml archiver.toml
mkdir -p data watch
touch denylist.txt
chmod 0600 archiver.toml denylist.txt
```

In this local copy, replace its `[paths]` table with:

```toml
[paths]
data_dir = "./data"
database = "./state.sqlite3"
denylist = "./denylist.txt"
watch_dir = "./watch"
```

Run the local examples below from this checkout. Relative paths resolve from the **process working directory**, not the TOML file's directory; paths do not expand shell variables or `~`. Use absolute paths for unattended operation.

Plan mode accepts the example's `REPLACE-...` chain placeholders. Before `--send`, replace **all** of them with your own endpoints, sender addresses, and intended registry address. There is no archiver default sender or registry. The Sepolia read RPC and wallet RPC must see the same registry. Calibration's wallet needs USDFC for deposits and FIL for gas; Sepolia's wallet needs ETH for gas. An ordinary read-only RPC cannot sign: the CLI needs wallet support for `eth_sendTransaction`, and Filecoin also uses `eth_signTypedData_v4`. See the [pinned wallet boundary](https://github.com/khaed1/claude/blob/52fa7147737b82518e279953b16fff5dee46dcd4/modelhub-cli/docs/chain.md).

Keep the edited TOML and runtime credentials out of version control. For unattended deployment, store the live TOML in a private location outside the checkout, as in the systemd and Docker examples.

Choose an accessible Kubo API or set `pin.provider = "pinata"` and supply the JWT at runtime through the variable named by `pin.pinata_jwt_env` (the example uses `PINATA_JWT`). The pinning service must return the CLI's exact bundle CID.

## Configuration reference

[config/archiver.example.toml](config/archiver.example.toml) contains sample values. **Every key below is required; none has an implicit default.** Unknown keys and missing keys are rejected, including settings for an unused pin provider. The examples are starting values, not defaults applied by the loader. See [core/config.py](src/modelhub_archiver/core/config.py).

| Key | TOML type / accepted value | Default | Meaning |
| --- | --- | --- | --- |
| `discovery.hf_api_url` | HTTP(S) string | None | Model listing/metadata base, normally `https://huggingface.co/api/models`. Does not change the separate CLI's HF endpoint. |
| `discovery.sort` | String: `"downloads"` | None | Listing order; the adapter requests descending downloads. |
| `discovery.limit` | Integer ≥ 1 | None | Maximum eligible listing candidates per pass. Automatic discovery also caps a larger command-line limit at this value. |
| `discovery.pipeline_tags` | Array of nonempty strings | None | Accept at least one listed pipeline tag; `[]` accepts all tags. |
| `discovery.min_downloads` | Integer ≥ 0 | None | Minimum downloads for automatic discovery. |
| `discovery.max_bytes_per_repo` | Integer ≥ 1, bytes | None | Automatic discovery filters the full HF metadata size; the selected CLI preview and download also enforce this cap. |
| `paths.data_dir` | Nonempty path string | None | Managed revision directories, downloads, manifests, torrents, and bundles. |
| `paths.database` | Nonempty path string | None | SQLite file; its parent also holds WAL and run-lock files. Persist this across runs. |
| `paths.denylist` | Nonempty path string | None | Readable UTF-8 denylist, reread at each check. An empty file is valid. |
| `paths.watch_dir` | Nonempty path string | None | External torrent-client handoff directory, used when seeding is enabled. |
| `torrent.trackers` | Nonempty array of HTTP(S)/UDP strings | None | One `--tracker` argument per entry; the pinned CLI accepts at most 16. |
| `seeding.enabled` | Boolean | None | `true` copies torrents to the watch folder and retains revision files. |
| `cli.command` | Nonempty string | None | Executable, or shell-like argument string such as `python3 -m modelhub_cli`. Split into arguments; no shell expansion or pipelines. |
| `cli.timeout_seconds` | Integer ≥ 1, seconds | None | Timeout for each CLI subprocess, not the entire pass or HF/Pinata HTTP requests. |
| `filecoin.network` | String: `"calibration"` | None | The only supported Filecoin network. |
| `filecoin.parallel` | Integer ≥ 1 | None | Required field, but the current storage step always passes `--parallel 4`. Keep the example's `4`; changing this field does not tune uploads. |
| `filecoin.https_mirrors` | Boolean | None | Required field, but the current storage step always passes `--https-mirrors`. Keep `true`; `false` does not disable mirrors. |
| `filecoin.fund` | Boolean | None | Allow a second upload attempt with `--fund` when the first attempt reports a deposit is needed and the quote fits the remaining USDFC budget. `false` never passes `--fund`; such a row is marked `failed` with `funding disabled`. |
| `pin.provider` | String: `"kubo"` or `"pinata"` | None | Bundle publisher. Kubo uses CLI `pin --provider ipfs`; Pinata uses `pinFileToIPFS` with `cidVersion: 1`. |
| `pin.kubo_api_url` | HTTP(S) string | None | Kubo base URL, e.g. `http://127.0.0.1:5001`, without `/api/v0/add`. The CLI also rejects credentials, queries, and fragments here. |
| `pin.pinata_api_url` | HTTP(S) string | None | Pinata base URL, normally `https://api.pinata.cloud`; the adapter appends `/pinning/pinFileToIPFS`. |
| `pin.pinata_jwt_env` | Environment-variable-name string | None | Name of the variable holding the runtime JWT, not the JWT itself. Read only when publishing to Pinata. |
| `chains.calibration.wallet_rpc_url` | HTTP(S) string or `REPLACE-...` | None | Passed as `--rpc-url` for Calibration uploads and funding. |
| `chains.calibration.read_rpc_url` | HTTP(S) string or `REPLACE-...` | None | Read-only Calibration RPC. Before each Filecoin send it must answer chain id 314159; it reads the payer's Filecoin Pay account and USDFC balance to bound exposure, and funding receipts to prove the deposit. A wrong chain or failed read fails the row before sending. |
| `chains.calibration.sender_address` | Nonzero EVM-address string or `REPLACE-...` | None | Calibration payer, passed as `--from`. The CLI's reported payer must equal it. Use a dedicated payer (see budgets). |
| `chains.sepolia.wallet_rpc_url` | HTTP(S) string or `REPLACE-...` | None | Wallet RPC for registry create/push transactions. |
| `chains.sepolia.read_rpc_url` | HTTP(S) string or `REPLACE-...` | None | Read RPC for registry lookup, head, fee estimates, and transaction receipts. |
| `chains.sepolia.sender_address` | Nonzero EVM-address string or `REPLACE-...` | None | Registry transaction sender, passed as `--from`. |
| `chains.sepolia.registry_address` | Nonzero EVM-address string or `REPLACE-...` | None | Same registry address for reads and CLI writes; supplied as `--registry`. |
| `chains.sepolia.relation` | String: `"BASE"` | None | New archive repositories are created with `--relation BASE`. |
| `budgets.usdfc_per_month` | Integer ≥ 0, USDFC base units (18 decimals) | None | Per UTC calendar month: bounds the payer's USDFC exposure before each Filecoin send and records proven cost afterwards. |
| `budgets.eth_gas_per_day` | Integer ≥ 0, wei | None | Per UTC day: bounds the Sepolia sender's spendable balance before each registry write and records receipt gas afterwards. |
| `budgets.bytes_per_day` | Integer ≥ 0, bytes | None | Daily verified HF download accounting, despite the example file's upload comment. |
| `budgets.disk_high_water_bytes` | Integer ≥ 0, bytes | None | Managed-data size threshold checked before downloads, also subject to filesystem free space. |

Value rules enforced by [core/config.py](src/modelhub_archiver/core/config.py): strings must be nonempty, printable and free of surrounding whitespace; integers must be TOML integers (not booleans or floats); addresses are `0x` plus 40 hex digits and nonzero; `pin.pinata_jwt_env` must be an identifier (`[A-Za-z_][A-Za-z0-9_]*`); both pin URLs are validated even for the provider not in use. `REPLACE-...` placeholders are accepted only in `chains.*` and only in plan mode.

## Commands and plan mode

`--config FILE` is required **before** the subcommand. These commands exist in [app.py](src/modelhub_archiver/app.py):

```sh
modelhub-archiver --config archiver.toml run
modelhub-archiver --config archiver.toml run --send
modelhub-archiver --config archiver.toml run --send --limit 2
modelhub-archiver --config archiver.toml run --send --limit 0
modelhub-archiver --config archiver.toml run --only HuggingFaceTB/SmolLM2-135M-Instruct
modelhub-archiver --config archiver.toml run --only timm/resnet18.a1_in1k@491b427b45c94c7fb0e78b5474cc919aff584bbf
modelhub-archiver --config archiver.toml status
modelhub-archiver --config archiver.toml report
modelhub-archiver --config archiver.toml retry HuggingFaceTB/SmolLM2-135M-Instruct
modelhub-archiver --config archiver.toml takedown HuggingFaceTB/SmolLM2-135M-Instruct
```

`run` defaults to **plan only**. It contacts HF and invokes CLI import previews; it can create/update SQLite discovery, preview, refusal, denial, and timing records. It does not download model files, make torrents, upload, fund, pin, send transactions, or reconcile receipts. It is not a full offline cost estimate of later stages. Only `run --send` drives those stages, still subject to policy and budget checks. The archiver has no `--dry-run` flag: omit `--send`.

`--limit N` limits new discovery, not already-active revisions; `--limit 0` resumes without discovering new candidates. `--only` takes one or more space-separated `OWNER/NAME` or `OWNER/NAME@COMMIT` targets and restricts both discovery and resume. A commit must be 40 lowercase hexadecimal digits. Explicit targets bypass popularity/tag/full-listing-size filters, but still undergo CLI preview, selected-size limits, denylist/takedown checks, and all send-time budgets. The discovery limit still truncates the explicit target list.

Long options must be spelled in full: `--s`, `--se` or `--sen` are usage errors (exit 2), never consent to `--send`.

`status` prints tab-separated repo, HF commit, stage, status, and redacted last error, with no header. `retry` prints `re-armed N row(s) for REPO`; `takedown` prints `takedown recorded for REPO`. Diagnostics go to stderr; URLs, bearer/basic credentials, JWTs, `hf_` tokens and credential query parameters are masked in errors and stored `last_error` text (plain `ipfs://` CIDs are kept).

`run` prints one compact JSON object: `planned`, `advanced`, `done`, `skipped`, `refused`, `blocked` (counts), `stopped_by` (`null` or the budget name), and `rows`, each with `repo`, `hf_commit`, `stage`, `status`, `outcome`, `advanced`, `last_error` and `timings` (`stage`, `started_at`, `ended_at`, `seconds`, `outcome`).

`report` prints one JSON object. Read it as follows:

| Key | Contents |
| --- | --- |
| `generated_at` | UTC ISO-8601 time of the report. |
| `rows[]` | One per `(repo, hf_commit)`: `stage`, `status`, `size_bytes`, `downloaded_bytes`, `uploaded_bytes`, `info_hash`, `piece_cids`, `bundle_cid`, `filecoin_txs`, `repo_create_tx`, `commit_push_tx`, `usdfc_spent` (base units), `gas_wei`, `last_error`, `discovered_at`, `updated_at`, `seq`. Amounts are JSON integers. |
| `budgets` | `usdfc_per_month`, `eth_gas_per_day`, `bytes_per_day`: `window` (`YYYY-MM` or `YYYY-MM-DD`, UTC), `cap`, `spent`, `reserved` (open holds), `remaining`, `reached`. `disk_high_water_bytes`: `cap`, `used`, `remaining`, `reached`. Amounts are decimal **strings**. |
| `totals` | `revisions`, `by_status`, and summed `size_bytes`, `downloaded_bytes`, `uploaded_bytes`, `usdfc_spent`, `gas_wei`. |
| `progress` | `rows[]` with registry `transactions` (`stage`, `tx`, `status` = `pending`/`mined`/`reverted`, `gas_paid_wei`), `observed_gas_wei`, `unresolved_intents` (registry stages whose last record is a send intent) and `stage_timings`; `totals` with `observed_gas_wei` and registry transaction counts by status. A nonempty `unresolved_intents`, or a `reserved` amount that does not drain, means an outcome is still unknown (see below). |

`retry REPO` re-arms **all** failed/blocked revisions for that repo at their saved stages, preserving outputs, history, transaction intents, and reservations. It does not run them. `takedown REPO` adds a durable local tombstone. Neither operation requires `--send`; both modify local state. Retry is refused for repos currently on the denylist or tombstoned.

| Exit | Meaning |
| --- | --- |
| 0 | Command completed. A run can still contain refused, failed, blocked, or pending rows; inspect its JSON and `report`. |
| 1 | Runtime/adapter/state failure escaping the run. |
| 2 | Usage, configuration, or argument-validation error. |
| 3 | Clean budget stop; `stopped_by` identifies the budget. |
| 4 | Another process holds the database run lock. |

## Stages, records, and crash recovery

The stage is the **last completed** stage, distinct from status. Stored stage/status strings are lowercase (`previewed`, `active`, `done`, `blocked`, etc.). SQLite uses WAL and full synchronization, with revision rows, append-only history/events, budget reservations, and tombstones. A file lock beside the database serializes runs, retries, and takedowns; the kernel releases it when the process exits.

| Completed stage | Work and durable records | What a later live run does |
| --- | --- | --- |
| `discovered` | Repo and resolved HF commit establish the row. This may be a transient/error checkpoint. | Obtains the pinned CLI preview, even if the repo is no longer in today's listing. |
| `previewed` | `hf import` resolves the commit and checks policy. Saves selected `size_bytes`, slug, source, licence, and build metadata in the preview event. | Checks disk, reserves download bytes, and calls the pinned `hf import --download`. Matching files from an interrupted import are verified and reused by the CLI. |
| `downloaded` | Saves `downloaded_bytes`; event records `manifest.json`, download path, and manifest digest. CLI checks HF file hashes. | Calls `torrent create --write-manifest` with configured trackers. |
| `torrent` | Saves `torrent.json`, the primary `info_hash`, and all build torrent paths/hashes in an event; hands off torrents when seeding is enabled. | Checks the Filecoin preview, then invokes `filecoin upload --send --parallel 4 --https-mirrors --write-manifest`, with budgeted `--fund` only if needed and enabled. |
| `filecoin` | Saves verified `filecoin.json` and its sha256, `uploaded_bytes`, `piece_cids`, returned funding hashes in `filecoin_txs`, and the **proven** `usdfc_spent` (see budgets). Events retain provider/copy details. A symlinked `torrent.json`/`filecoin.json` is refused. | Re-hashes `filecoin.json` against the recorded sha256 (missing, symlinked or changed → `blocked`), builds the bundle with CLI `pin --provider dry-run --bundle-out`, then publishes through the selected provider. |
| `pinned` | Saves `bundle_cid` only when the publisher CID equals the CLI CID (after removing an optional `ipfs://` prefix). | Reads `repoIdOf(slug)`, `repoExists`, and `headOf` using the pinned `modelhub_cli/abis`. Creates an absent repo with `BASE`, then pushes with the current head as `--parent-hash`. |
| `registered` | Saves `repo_create_tx` when needed, `commit_push_tx`, and `gas_wei` after successful **verified** receipts: chain 11155111, the configured sender and registry, and exactly one `RepoCreated`/`CommitPushed` event decoded with the pinned ABI whose fields match. A receipt failing these checks is logged `unverified` and the row is `blocked`, never re-sent. Send intents, hashes, receipts, and recorded head also live in events. | Applies retention/cleanup, then marks `done`. |

Before every stage after `previewed`, the disk high-water mark is checked again. `run` without `--send` stops after `previewed` (it marks newly denied rows `denied` and reports the rest as `planned`).

Revision files live under `data_dir/<owner>/<name>/<hf_commit>/`, with downloads in `files/`, generated torrents in `torrents/`, the three manifests beside them, and a `<owner>--<name>@<hf_commit>.bundle.json` bundle. Keep the database and these files together for resume. Back up SQLite consistently, including any active WAL; a JSON report is not a restore backup.

After a crash, `run --send` resumes selected `active` rows before driving new work. It reuses completed stages and reconciles saved registry hashes before considering another send. Pending receipts leave the row `active`; the production wiring checks once per pass and does not poll indefinitely. A new HF head is picked up on a subsequent discovery pass after an active older revision finishes.

Transaction intents are written before Filecoin and registry sends. A crash between an intent and a saved outcome is deliberately blocked instead of replayed. Local torrent/bundle creation and pin publishing may be repeated after interruption. Registry hashes may exist only in the event log while the row's transaction fields are still null.

CLI licence/hash/private/disabled/gated refusals are logged as `refused`, never overridden. Oversize previews are `skipped`; a download-time CLI size refusal is `refused`. The service supplies no licence override or slug override. `done`, `refused`, `denied`, and `skipped` rows are terminal; changing a size limit or removing a denylist entry does not re-arm such a revision.

## Budgets and their limits

The four budgets apply to the shared database, across models and runs. A guarded action that would exceed a cap stops the pass cleanly **before** the send, with exit 3 and `stopped_by` naming the budget; the row stays `active` and the next pass continues it. Reaching a cap exactly is allowed; a zero cap prohibits positive work charged to that budget. Windows are UTC: `usdfc_per_month` uses calendar months (`YYYY-MM`), the other two use days (`YYYY-MM-DD`). Registry receipt recovery after a crash charges the receipt's UTC block day.

**Pending holds.** Each guarded send first writes a reservation (a *hold*) and a durable intent in one SQLite transaction. A proven outcome replaces the hold with the actual cost; a definite pre-send failure releases it. A hold whose outcome is unknown stays open through restarts and counts against **every later window** until reconciled, so waiting for the next day or month does not free it. `report.budgets.*.reserved` shows open holds.

| Budget | What is held before the send | What is recorded after | Limit to understand |
| --- | --- | --- | --- |
| `usdfc_per_month` | The payer's whole **exposure**: free Filecoin Pay funds (`funds - lockupCurrent`) not already counted as credit, plus, only for a `--fund` attempt, the payer's entire USDFC wallet balance. Read through `chains.calibration.read_rpc_url`. Stops if the budget is exhausted, the CLI's deposit quote exceeds what remains, or the exposure exceeds what remains. | Proven cost: the USDFC `Transfer(payer → Filecoin Pay)` in the funding receipt plus the drop in free Pay funds across the upload; unused deposit becomes credit. Missing evidence → `blocked`, hold kept. | The exposure includes funds the upload may never touch, so a payer holding more USDFC than the remaining month's budget is refused every time. |
| `eth_gas_per_day` | `hold = sender balance - open gas holds`, read through `chains.sepolia.read_rpc_url`. Stops unless `0 < hold`, `hold ≥ fee estimate` and `hold ≤ remaining day allowance`. The estimate is `(gas price + latest base fee) × limit` with limits 1,250,000 (repo create) and 1,500,000 (commit push). | `gas_used × effective_gas_price` from the receipt, including reverted transactions. | The whole spendable balance is held, so the sender's balance must not exceed the remaining daily allowance. Estimates are accounting only; the wallet chooses actual gas and fees. |
| `bytes_per_day` | The selected preview size before `hf import --download`. | The CLI's verified `totalBytes` once per revision, including reused files. | Counts logical downloads, not wire traffic, retries, Filecoin upload copies or seeding bandwidth (the example TOML comment saying "uploaded" is inaccurate). |
| `disk_high_water_bytes` | Before downloading: bytes already under `data_dir` plus the remaining planned download, and filesystem free space. Re-checked with zero planned bytes before every later stage. | — | Not a quota or continuous monitor. Torrents, manifests and bundles add bytes later; `watch_dir`, SQLite outside `data_dir` and the seeder's data are not counted. Leave headroom. |

The example allows 5 USDFC, 0.01 ETH gas per day, 50 GiB of logical downloads per day and a 200 GiB managed-data threshold. These are example allocations, not recommended funding.

**Payer and sender constraints.** Because exposure and gas are bounded by *balances*, the budgets only hold for **dedicated accounts used by nothing else**:

- Calibration payer (`chains.calibration.sender_address`): keep free Filecoin Pay funds plus (when `filecoin.fund = true`) its USDFC wallet balance at or below the remaining monthly USDFC budget, and its USDFC wallet at or above any deposit quote. It also needs FIL for gas. The CLI's reported payer must equal this address, otherwise the outcome is treated as unknown (`blocked`).
- Sepolia sender (`chains.sepolia.sender_address`): keep its ETH balance at or below `eth_gas_per_day` minus what was spent today, and above one fee estimate (with the example cap, 0.01 ETH covers a create plus a push only while `(gas price + base fee) × 1,500,000` stays under it). Both RPCs must answer the expected chain ids (314159, 11155111).
- Another process spending from these accounts makes the archiver's accounting incomplete; it cannot see or bound that spending.

**What cannot be bounded.** FIL gas on Calibration; pinning-provider charges (Kubo hosting, Pinata plan); ongoing Filecoin storage charges: after upload the payment rail keeps charging `lockupRate` per epoch while the Pay account has funds, and only the rate change is recorded, not a monthly charge; retention ends when the account runs dry, so an upload is not permanent storage; wallet-chosen fees above the estimate; spending by anything else using the same accounts; and costs of a send whose outcome is unknown until it is reconciled. The CLI has no on-chain spending cap. Review `report`, wallet history and provider invoices before and after sending.

For a budget stop, resolve the reported limit (wait for the next UTC window, lower a balance, or deliberately raise a cap) and run again; `retry` is not needed for an `active` row. Do not remove reservations to make room for a send whose outcome is unknown.

## Denylist and takedowns

The denylist (`paths.denylist`, UTF-8, a BOM is tolerated) is one HF repository per line. Matching ignores case and accepts `owner/name`, the same prefixed by `https://huggingface.co/`, `http://huggingface.co/`, `hf.co/` or `archive/`, or `owner/*` for every repo of an owner. Blank lines, lines starting with `#`, and anything after ` #` or a tab followed by `#` are ignored. It is checked before any download, so a denied repo is never fetched. Missing, unreadable, or invalid UTF-8 input raises an error and prevents affected work; it never becomes an empty denylist.

The engine rereads policy at stage boundaries, including before download and registry publication. A takedown procedure is:

1. Add the actual repository to the denylist immediately, and stop future scheduling if using the timer. A file edit cannot cancel an already-running CLI operation.
2. Once the current pass releases the lock, run `takedown` to persist a tombstone. If you interrupt a send, reconcile its outcome before retrying anything.
3. Stop the corresponding external seed, remove its watch-folder torrent, and handle existing pins/storage copies through their providers as appropriate.

For example, to deny this named repository using the local setup:

```sh
printf '%s\n' 'HuggingFaceTB/SmolLM2-135M-Instruct' >> denylist.txt
modelhub-archiver --config archiver.toml takedown HuggingFaceTB/SmolLM2-135M-Instruct
```

A tombstone prevents later re-archiving even if its file entry is removed. There is no command to undo a tombstone. Takedown does not erase existing registry commits, revoke Filecoin copies, unpin bundles, delete downloaded files, or control another process's seeding. Preserve the database and denylist when moving the service; starting with a fresh database discards tombstones and accounting.

## Seeding and local retention

With `seeding.enabled = true`, each created torrent is atomically copied to `paths.watch_dir/<infoHash>.torrent`. The external client must map each torrent to the retained files under that revision's `files/` directory and verify them before seeding. A watch folder alone cannot infer this mapping: multi-file torrents use the build ID as their top-level folder name. Configure the client's content paths accordingly without moving files the archiver still needs. See the [pinned torrent layout](https://github.com/khaed1/claude/blob/52fa7147737b82518e279953b16fff5dee46dcd4/modelhub-cli/docs/torrent.md).

Seeding retains completed files, manifests, torrents, and bundles. With seeding disabled, torrents are still created and included in manifests, but no watch copy is made. The engine deletes the managed revision directory only after `registered` and a verified bundle CID, then marks it `done`. “Verified” here means the CLI upload/manifest checks, matching publisher CID, and successful registry receipts; the archiver does not perform an independent end-to-end retrieval.

There is no background garbage collector. Failed, blocked, refused, or denied rows can retain files; watch files are never removed by cleanup. Changing seeding settings after a row is already `done` does not retroactively hand off its torrents or delete its retained files.

## Blocked and failed rows

Read `status`, `report`, and the saved error before using `retry`.

| Situation | Operator action |
| --- | --- |
| CID mismatch at pinning | Check the publisher and exact bundle bytes. Kubo's chunking/UnixFS representation can differ from the CLI's raw CIDv1. Configure a compatible publisher, then retry the repo and run it again. The guard compares CIDs on every attempt; never substitute the publisher's different CID in state. |
| Saved registry hash, no receipt yet | Leave the row `active` and run again later; recovery looks up the saved hash without resending. If a read failure marked it `failed`, fix the RPC issue and retry first. |
| Filecoin manifest digest mismatch before pin (`filecoin.json` missing, symlinked or changed since the Filecoin step) | Restore the exact manifest from backup; never edit it to match. If it cannot be restored the revision cannot be pinned safely. |
| `Filecoin cost evidence missing` (funding receipt or Pay-account read unavailable after an upload) | The upload may have happened and the USDFC hold stays open. Check the funding tx and Pay account on Calibration. As for any unknown outcome below, there is no reconciliation command. |
| Registry receipt `unverified` (wrong chain, sender, target or event) | Inspect the transaction on Sepolia and the configured registry/sender. Fix the configuration, but the saved transaction is not re-sent. |
| Filecoin send with no saved outcome, or registry intent with no saved transaction hash | Inspect the wallet/provider history, preserve the database/events, and establish what happened externally. **There is no operator reconciliation/clear command in this release.** `retry` only changes status; recovery sees the unresolved intent and blocks again, retaining reservations. Leave it blocked until a reviewed state-reconciliation repair is available. |
| Definite failure, such as missing Synapse dependencies, funding disabled, incomplete Filecoin copies, or a reverted registry transaction | Fix the reported cause, examine any recorded costs/partial upload, then retry. Existing stages and history remain; a known failed attempt may be attempted again. |

Kubo/Pinata publishing is accepted only when the CID matches; the [CLI pin documentation](https://github.com/khaed1/claude/blob/52fa7147737b82518e279953b16fff5dee46dcd4/modelhub-cli/docs/pin.md) explains why provider acceptance alone is insufficient. Identical bytes can produce a different CID when encoded differently; the service will block rather than loosen its check.

After fixing a retryable problem, restrict the next pass to the affected repository:

```sh
modelhub-archiver --config archiver.toml retry HuggingFaceTB/SmolLM2-135M-Instruct
modelhub-archiver --config archiver.toml run --send --limit 0 --only HuggingFaceTB/SmolLM2-135M-Instruct
```

Do not delete the database, edit intent history, fabricate transaction hashes, or assume a timeout means nothing was sent. None of those is a supported recovery procedure.

## systemd timer

The supplied [service](deploy/systemd/modelhub-archiver.service) runs `run --send` as `modelhub-archiver:modelhub-archiver`; the [timer](deploy/systemd/modelhub-archiver.timer) schedules it daily at **03:00 UTC**, with up to 900 seconds of random delay and a catch-up run after downtime (`Persistent=true`).

For a first deployment, create that service account if it does not exist. Use the example's absolute `/etc/modelhub-archiver` and `/var/lib/modelhub-archiver` paths in the deployment TOML. Provision readable configuration/denylist files and state directories owned by the service account. The unit's `StateDirectory` creates the state base; its `ProtectSystem=strict` permits writes under `/var/lib/modelhub-archiver` only. If your data/watch/database paths differ, explicitly allow those paths in a local unit override.

The unit expects `/usr/local/bin/modelhub-archiver`. If the checkout and virtual environment from the install section are under `/opt/modelhub-archiver`, install the units and open a local override:

```sh
sudo install -m 0644 deploy/systemd/modelhub-archiver.service /etc/systemd/system/modelhub-archiver.service
sudo install -m 0644 deploy/systemd/modelhub-archiver.timer /etc/systemd/system/modelhub-archiver.timer
sudo systemctl edit modelhub-archiver.service
```

Use this override for that layout (adjust paths to your actual installation):

```ini
[Service]
ExecStart=
ExecStart=/opt/modelhub-archiver/.venv/bin/modelhub-archiver --config /etc/modelhub-archiver/archiver.toml run --send
Environment="PATH=/opt/modelhub-archiver/.venv/bin:/usr/local/bin:/usr/bin:/bin"
Environment="MODELHUB_SYNAPSE_DIR=/opt/modelhub-archiver/synapse"
```

The service does not inherit your interactive shell environment. For Pinata, supply the configured JWT variable through a protected runtime environment file referenced by a local `EnvironmentFile=` override. Make the installed package and Synapse folder readable to the service account. Plan and perform a reviewed live pass under that account/environment before enabling unattended spending:

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now modelhub-archiver.timer
sudo systemctl status modelhub-archiver.timer
sudo journalctl -u modelhub-archiver.service
```

`sudo systemctl stop modelhub-archiver.timer` stops future scheduled starts; it does not cancel a running pass. Exit 3 is a clean application budget stop, but the unmodified systemd unit still reports it as a failed service invocation. Use the JSON `stopped_by` field to distinguish it from an operational failure, or add `SuccessExitStatus=3` in the local override if a budget stop should not count as a failure. Exit 4 (lock held) cannot happen between timer runs because `Type=oneshot` never starts a second instance, but can if you run the CLI by hand during a pass. A pending receipt leaves the row `active`; the next timer run looks it up again. Note that the unit runs **`run --send`**: enabling the timer is the standing consent to spend within the budgets.

## Docker

The [Dockerfile](Dockerfile) includes Python 3.11, the pinned CLI, and Node 20. It runs as UID/GID **10001:10001**, defaults to plan mode, and does not include a scheduler, npm, or a populated Synapse folder. Build from the checkout:

```sh
docker build -t modelhub-archiver .
```

Prepare host configuration under `/etc/modelhub-archiver` with the example's absolute container paths, and persistent state under `/var/lib/modelhub-archiver`. Grant UID/GID 10001 read access to config/denylist and write access to state/data/watch. Mount the whole state directory so SQLite's WAL and lock survive with the database:

```sh
docker run --rm \
  --mount type=bind,src=/etc/modelhub-archiver,dst=/etc/modelhub-archiver,readonly \
  --mount type=bind,src=/var/lib/modelhub-archiver,dst=/var/lib/modelhub-archiver \
  modelhub-archiver --config /etc/modelhub-archiver/archiver.toml run
```

For a live pass, mount the Synapse folder prepared earlier (with dependencies compatible with the container's platform), supply its path, and explicitly add `--send`:

```sh
docker run --rm \
  --mount type=bind,src=/etc/modelhub-archiver,dst=/etc/modelhub-archiver,readonly \
  --mount type=bind,src=/var/lib/modelhub-archiver,dst=/var/lib/modelhub-archiver \
  --mount "type=bind,src=$(pwd)/synapse,dst=/opt/synapse,readonly" \
  --env MODELHUB_SYNAPSE_DIR=/opt/synapse \
  modelhub-archiver --config /etc/modelhub-archiver/archiver.toml run --send
```

With the example Pinata variable, add `--env PINATA_JWT` before the image name to pass an already-provisioned host variable; use your configured variable name if different. Never bake RPC credentials or JWTs into the image. Configure RPC/Kubo URLs reachable **from the container**: its `127.0.0.1` is not the host. An external seeder needs both the watch folder and correct access/mapping to retained data. Schedule one-pass containers externally, using the same persistent database.

## Calibration/Sepolia e2e exercise

[scripts/e2e_testnet.py](scripts/e2e_testnet.py) is the requester-run exercise. It pins two Apache-2.0 models in its `MODELS` constant, with a combined selected size of **57,093,514 bytes**, below 1 GB:

| Repository | HF commit | Selected bytes |
| --- | --- | ---: |
| `timm/mobilenetv3_small_100.lamb_in1k` | `76b303ec28c466e9df37f4745dfb7aef20ab87ae` | 10,246,897 |
| `timm/resnet18.a1_in1k` | `491b427b45c94c7fb0e78b5474cc919aff584bbf` | 46,846,617 |

**The live exercise has not been run by this project's authors; live behaviour is unverified.** The requester supplies their own Calibration and Sepolia wallet RPCs, read RPCs, sender addresses, registry address and funds. The [upstream SmolLM2 manual run](https://github.com/khaed1/claude/blob/52fa7147737b82518e279953b16fff5dee46dcd4/imd/hf-archive/README.md) is a CLI reference, not evidence that this script has run.

Run it from the same environment as the service (it calls `modelhub_archiver.app.main` in-process, so `pip install .` and the pinned CLI must be installed, and `MODELHUB_SYNAPSE_DIR` set):

```sh
python3.11 -B scripts/e2e_testnet.py --help
python3.11 -B scripts/e2e_testnet.py --config archiver.toml
python3.11 -B scripts/e2e_testnet.py --config archiver.toml --send
python3.11 -B scripts/e2e_testnet.py --config archiver.toml --send --resume-attempts 5 --resume-wait 60
```

| Flag | Meaning |
| --- | --- |
| `--config FILE` | Required. The same TOML as the service. |
| `--send` | Consent to spend. Without it the script reads the config and prints one fixed `{"event":"plan",...}` line (models, `sendRequired`, chain ids 314159/11155111) without any network contact, and exits 0. Abbreviations are rejected. |
| `--resume-attempts N` | 0–20, default 3: bounded receipt look-ups after the send pass, only while every pin is `pending` or completed. |
| `--resume-wait SECONDS` | 0–600, default 30: pause before each look-up. |

Before any send, `--send` checks, in order: no `REPLACE-...` placeholder; `discovery.limit ≥ 2`, `max_bytes_per_repo ≥ 46,846,617`, `bytes_per_day` and `disk_high_water_bytes ≥ 57,093,514` (refused before any network contact); `eth_chainId` of both **wallet** RPCs is 314159 and 11155111; both CLI previews report the pinned commit, `apache-2.0`, not gated, the CLI slug, the exact byte counts and builds of at least 127 bytes. Then it runs `run --send --only <both pins>` and `report`. Budgets, the denylist and tombstones apply as in a normal pass; popularity and tag filters do not. Decide on seeding (file retention) before starting, and fund the payer and sender within the constraints in the budgets section: the USDFC exposure and gas balance rules apply here too, so an over-funded account stops the exercise with exit 3.

Output is JSON lines on stdout (all keys sorted), diagnostics on stderr as `e2e error: ...` (redacted, at most 300 characters):

- `{"event":"stage",...}`: per-stage timings, starting with a `preflight` stage per model.
- `{"event":"resume_attempt",...}` / `{"event":"resume_error",...}`: each bounded look-up.
- `{"event":"resume","pending",...,"command",...}`: printed when receipts are still pending; `command` is the exact `modelhub-archiver --config FILE run --send --limit 0 --only <pins>` to run later. It looks up saved hashes and never re-sends.
- `{"event":"model",...}`: per model `repo`, `commit`, `registered`, `infoHash`, `pieceCIDs`, `bundleCID`, `txHashes` (`filecoin` funding txs, `repoCreate`, `commitPush`), `transactions` with `gasPaidWei`, `stages` timings, `persistedStages`, `outcome`, `lastError`.
- `{"event":"summary",...}`: last line, with `archiverExitCode`, `resumeExitCodes`, `registered`, `outcome`, `stoppedBy`, `models`.

Filecoin hashes are limited to what the CLI exposes (funding transactions), not every internal SDK transaction.

| Exit | Meaning |
| --- | --- |
| 0 | Both pins `registered`/`done` and the archiver exited 0. |
| 1 | A pin failed, or a runtime/CLI/transport error. |
| 2 | Usage, configuration, limit or preflight refusal (nothing sent). |
| 3 | A budget stopped the pass. |
| 5 | A pin is `blocked` (unknown outcome, CID mismatch, unverified receipt). |
| 6 | Receipts still pending after the bounded look-ups. |

The worst per-model outcome decides the code (failed, blocked, budget stop, pending). **Safe resumption:** re-running the same `--send` command against the same database resumes active work and never repeats a completed stage; for exit 6 prefer the printed `resume` command. Exit 5 and 1 need the blocked/failed handling above first; do not delete the database or start a new one to "retry" the exercise, as that discards the holds and intents that prevent double spending.

## Development and checks

The service uses the standard library except for the registry adapter's lazy `web3` import and the external CLI (`modelhub_cli` is imported lazily to load its packaged ABI). There is no development extras group. With the virtual environment from the install section active, install the tools and run from the checkout:

```sh
python -B -m pip install pytest mypy
python3.11 -B tools/check.py all
python -B -m pytest -q -p no:cacheprovider
python -B -m mypy --strict --cache-dir=/dev/null src scripts/e2e_testnet.py
```

`tools/check.py` parses every Python file and runs standard-library `unittest` discovery for the named test folders (`all` selects every folder under `tests/`); it needs Python 3.11+ and re-executes a suitable `python3.x` from PATH. The suites fake HF, CLI subprocesses, chains and providers; no network, wallet or model download is used. `tests/runbook` checks this README against the code: every configuration key against the example TOML and the loader, the entry point, the systemd unit/timer, Dockerfile and script paths, the CLI pin, gas estimate limits, exit codes and the exact e2e model pins. [docs/validation.md](docs/validation.md) records the latest results, what was not run (Docker build, systemd, live e2e) and how to reproduce them. Keep scratch work in `test/scratch/` and do not commit dependencies, caches or build output.
