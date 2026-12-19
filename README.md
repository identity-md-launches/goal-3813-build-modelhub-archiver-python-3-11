# modelhub-archiver

`modelhub-archiver` mirrors popular public Hugging Face model revisions into the non-KYC model hub. It discovers models by download count, imports and verifies a pinned revision, creates torrents, uploads shards to Filecoin **Calibration** (314159), publishes a manifest/README bundle, and registers it on **Sepolia** (11155111).

The service calls the separately installed `modelhub` program with argument lists and parses its JSON stdout. HF discovery uses HTTP; registry reads use the CLI's pinned ABI through a lazy `web3` adapter; the Pinata option uploads the CLI-built bundle directly. The CLI handles imports, torrent construction, Filecoin uploads, bundle construction, and registry writes. Its supported revision is **52fa7147737b82518e279953b16fff5dee46dcd4**.

There is no BitTorrent client, frontend, contract deployment/change, or mainnet workflow. The service accepts no blockchain private keys: both chains sign through the wallets behind their configured RPC URLs. Do not put keys or seed phrases in configuration, environment variables, images, or SQLite. RPC credentials and Pinata JWTs still need private storage.

SQLite keeps one row per `(repo, hf_commit)`. A new HF revision gets a new row and registry commit under the same lowercase `archive/<owner>/<name>` slug. An unchanged completed revision is skipped. Times and budget windows are UTC.

## Install

Use a POSIX host (the run lock uses `fcntl`), Python **3.11 or newer**, Git for the pinned pip installation, and Node.js **20 or newer** with npm. From this checkout:

```sh
python3 -B --version
node --version
npm --version
python3 -B -m venv .venv
. .venv/bin/activate
python -B -m pip install .
python -B -m pip install "git+https://github.com/khaed1/claude@52fa7147737b82518e279953b16fff5dee46dcd4#subdirectory=modelhub-cli"
modelhub --version
modelhub-archiver --help
```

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
| `filecoin.fund` | Boolean | None | Allow a second upload attempt with `--fund` after the requested deposit fits the USDFC budget. `false` never authorizes a deposit. |
| `pin.provider` | String: `"kubo"` or `"pinata"` | None | Bundle publisher. Kubo uses CLI `pin --provider ipfs`; Pinata uses `pinFileToIPFS` with `cidVersion: 1`. |
| `pin.kubo_api_url` | HTTP(S) string | None | Kubo base URL, e.g. `http://127.0.0.1:5001`, without `/api/v0/add`. The CLI also rejects credentials, queries, and fragments here. |
| `pin.pinata_api_url` | HTTP(S) string | None | Pinata base URL, normally `https://api.pinata.cloud`; the adapter appends `/pinning/pinFileToIPFS`. |
| `pin.pinata_jwt_env` | Environment-variable-name string | None | Name of the variable holding the runtime JWT, not the JWT itself. Read only when publishing to Pinata. |
| `chains.calibration.wallet_rpc_url` | HTTP(S) string or `REPLACE-...` | None | Passed as `--rpc-url` for Calibration uploads and funding. |
| `chains.calibration.read_rpc_url` | HTTP(S) string or `REPLACE-...` | None | Required and validated, but currently unused for reads or reconciliation. Filecoin operations use the wallet RPC. |
| `chains.calibration.sender_address` | Nonzero EVM-address string or `REPLACE-...` | None | Calibration payer, passed as `--from`. |
| `chains.sepolia.wallet_rpc_url` | HTTP(S) string or `REPLACE-...` | None | Wallet RPC for registry create/push transactions. |
| `chains.sepolia.read_rpc_url` | HTTP(S) string or `REPLACE-...` | None | Read RPC for registry lookup, head, fee estimates, and transaction receipts. |
| `chains.sepolia.sender_address` | Nonzero EVM-address string or `REPLACE-...` | None | Registry transaction sender, passed as `--from`. |
| `chains.sepolia.registry_address` | Nonzero EVM-address string or `REPLACE-...` | None | Same registry address for reads and CLI writes; supplied as `--registry`. |
| `chains.sepolia.relation` | String: `"BASE"` | None | New archive repositories are created with `--relation BASE`. |
| `budgets.usdfc_per_month` | Integer ≥ 0, USDFC base units | None | Monthly recorded funding-deposit allowance; USDFC has 18 decimals. |
| `budgets.eth_gas_per_day` | Integer ≥ 0, wei | None | Daily Sepolia registry-gas allowance. |
| `budgets.bytes_per_day` | Integer ≥ 0, bytes | None | Daily verified HF download accounting, despite the example file's upload comment. |
| `budgets.disk_high_water_bytes` | Integer ≥ 0, bytes | None | Managed-data size threshold checked before downloads, also subject to filesystem free space. |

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

`status` prints tab-separated repo, HF commit, stage, status, and last error, with no header. `report` emits JSON with `generated_at`, `rows`, `budgets`, and `totals`; row records include timestamps, sizes, costs, and available CIDs/hashes. Budget amounts are decimal strings, while row and total amounts are JSON integers. `run` emits a JSON summary and per-row stage timings; diagnostics go to stderr.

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
| `filecoin` | Saves verified `filecoin.json`, `uploaded_bytes`, `piece_cids`, returned funding hashes in `filecoin_txs`, and recorded `usdfc_spent`. Events retain provider/copy details. | Builds the bundle with CLI `pin --provider dry-run --bundle-out`, then publishes through the selected provider. |
| `pinned` | Saves `bundle_cid` only when the publisher CID equals the CLI CID (after removing an optional `ipfs://` prefix). | Reads `repoIdOf(slug)`, `repoExists`, and `headOf` using the pinned `modelhub_cli/abis`. Creates an absent repo with `BASE`, then pushes with the current head as `--parent-hash`. |
| `registered` | Saves `repo_create_tx` when needed, `commit_push_tx`, and `gas_wei` after successful receipts. Send intents, hashes, receipts, and recorded head also live in events. | Applies retention/cleanup, then marks `done`. |

Revision files live under `data_dir/<owner>/<name>/<hf_commit>/`, with downloads in `files/`, generated torrents in `torrents/`, the three manifests beside them, and a `<owner>--<name>@<hf_commit>.bundle.json` bundle. Keep the database and these files together for resume. Back up SQLite consistently, including any active WAL; a JSON report is not a restore backup.

After a crash, `run --send` resumes selected `active` rows before driving new work. It reuses completed stages and reconciles saved registry hashes before considering another send. Pending receipts leave the row `active`; the production wiring checks once per pass and does not poll indefinitely. A new HF head is picked up on a subsequent discovery pass after an active older revision finishes.

Transaction intents are written before Filecoin and registry sends. A crash between an intent and a saved outcome is deliberately blocked instead of replayed. Local torrent/bundle creation and pin publishing may be repeated after interruption. Registry hashes may exist only in the event log while the row's transaction fields are still null.

CLI licence/hash/private/disabled/gated refusals are logged as `refused`, never overridden. Oversize previews are `skipped`; a download-time CLI size refusal is `refused`. The service supplies no licence override or slug override. `done`, `refused`, `denied`, and `skipped` rows are terminal; changing a size limit or removing a denylist entry does not re-arm such a revision.

## Budgets and their limits

The four budgets apply to the shared database, across models and runs. A guarded action that would exceed a cap stops the pass with exit 3 and leaves its row `active`. Reaching a cap exactly is allowed; the next positive reservation cannot fit. A zero cap prohibits positive work charged to that budget.

Open reservations survive a crash and count in **every later window** until settled or released. Waiting until tomorrow does not release an unresolved spend. Settled USDFC uses UTC calendar months; gas and download bytes use UTC days. Most settlement is charged in the current window; registry receipt recovery after a crash uses the receipt's UTC block time.

| Budget | Current accounting | Limit to understand |
| --- | --- | --- |
| `usdfc_per_month` | First tries Filecoin without `--fund`. If funding is needed and allowed, reserves the CLI's requested deposit before the funded attempt. If a funding hash returns, books that requested amount; if no deposit occurred, books zero. | The success JSON does not expose a final deposited amount. This is deposit accounting, not metering of all ongoing storage charges or an on-chain spending cap. A pre-funded Filecoin Pay account can be used without a new reservation. |
| `eth_gas_per_day` | Reserves a fee estimate for each registry create/push; settles `gas_used × effective_gas_price`, including reverted transactions. Current estimates use 600,000 gas for creation and 1,500,000 for push, multiplied by gas price plus latest base fee. | These are accounting estimates, not transaction gas limits. The wallet chooses fees and gas; actual receipts may exceed the reservation and cap. The default engine does not restrict wallet balances. |
| `bytes_per_day` | Reserves the selected preview size before HF download; settles the CLI's verified `totalBytes` once for that revision, including reused files. | Counts logical completed downloads, not wire traffic, retries, Filecoin upload copies, or seeding bandwidth. The example's “Bytes uploaded” comment does not describe the implementation. |
| `disk_high_water_bytes` | Before downloading, compares existing file bytes under `data_dir` plus remaining planned download against the high-water mark, and checks filesystem free space. An interrupted download's existing files are counted once on disk. | Not a filesystem quota or continuous monitor. Later manifests/torrents/bundles can add bytes; watch files, SQLite outside `data_dir`, and external-client data are outside this tree. Leave headroom. |

The example allows 5 USDFC in base units, 0.01 ETH in wei, 50 GiB of logical downloads per day, and a 200 GiB managed-data threshold. Those are example allocations, not recommended funding amounts.

**The CLI provides no hard USDFC funding cap, and wallet-selected gas fees can exceed estimates. Use dedicated Calibration and Sepolia accounts funded within your budgets, including any pre-funded Filecoin Pay balance.** FIL gas, pinning-provider charges, and continuing Filecoin storage charges are not tracked by these four controls. Filecoin retention depends on the Pay account remaining funded; an upload is not permanent storage. Review `report` and wallet/provider activity before and after sending.

For a budget stop, resolve the reported capacity limit or deliberately adjust configuration, then run again; `retry` is not needed for an `active` row. Do not remove reservations to make room for a send whose outcome is unknown.

## Denylist and takedowns

The denylist is one HF repository per line. Matching ignores case and accepts `owner/name`, its `https://huggingface.co/owner/name` URL, `archive/owner/name`, or `owner/*`. Blank lines, lines starting with `#`, and trailing comments separated by whitespace are ignored. Missing, unreadable, or invalid UTF-8 input raises an error and prevents affected work; it never becomes an empty denylist.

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

`sudo systemctl stop modelhub-archiver.timer` stops future scheduled starts; it does not cancel a running pass. Exit 3 is a clean application budget stop, but the unmodified systemd unit still reports it as a failed service invocation. Use the JSON `stopped_by` field to distinguish it from an operational failure.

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

[scripts/e2e_testnet.py](scripts/e2e_testnet.py) pins two Apache-2.0 models and expects a combined selected size of **57,093,514 bytes**, below 1 GB:

| Repository | HF commit | Selected bytes |
| --- | --- | ---: |
| `timm/mobilenetv3_small_100.lamb_in1k` | `76b303ec28c466e9df37f4745dfb7aef20ab87ae` | 10,246,897 |
| `timm/resnet18.a1_in1k` | `491b427b45c94c7fb0e78b5474cc919aff584bbf` | 46,846,617 |

**The live e2e exercise has not been run by this project's authors.** The requester must supply their own wallet RPCs, sender addresses, registry, and funds. The [upstream SmolLM2 manual run](https://github.com/khaed1/claude/blob/52fa7147737b82518e279953b16fff5dee46dcd4/imd/hf-archive/README.md) is a CLI reference, not evidence that this service's e2e script has been run.

```sh
python3 -B scripts/e2e_testnet.py --help
python3 -B scripts/e2e_testnet.py --config archiver.toml
python3 -B scripts/e2e_testnet.py --config archiver.toml --send
```

The default reads configuration and prints a fixed **no-network plan**, unlike the normal archiver's HF-contacting plan. The live form checks the two wallet chain IDs, previews both pins before either download, rejects changes in licence/commit/slug/selected size, then runs the ordinary pipeline with those two explicit targets.

Use `discovery.limit >= 2` and per-repo/byte/disk allowances sufficient for both models, including any existing reservations/data. Popularity/tag filters do not apply to these explicit targets; denylist, tombstones, CLI checks, and budgets do. Configure the same working directory/environment as the main service. Decide whether to retain files with seeding before starting.

The script prints JSON lines for stage timings, per-model `infoHash`, `pieceCIDs`, `bundleCID`, available `txHashes`, and a final summary. Filecoin hashes are limited to what the CLI exposes (funding transactions), not every internal SDK transaction. Exit 0 requires both rows to be `registered`/`done`; a pending row or budget stop produces exit 1 even if the archiver pass itself returned normally. Usage/config/preflight validation errors use exit 2. Re-running with the same state resumes active work; blocked/failed rows still need the handling above.

## Development and checks

The service uses the Python standard library except for the registry adapter's lazy `web3` import and the external CLI; `modelhub_cli` is also imported lazily there to load its packaged ABI. The project does not define a development extras group. Install pytest and mypy in your development environment, then run from the checkout:

```sh
python3 -B -m pip install pytest mypy
python3 -B tools/check.py layout && test -s README.md
python3 -B tools/check.py all
python3 -B -m pytest -p no:cacheprovider
python3 -B -m mypy --strict --cache-dir=/dev/null src
```

`tools/check.py` parses Python sources and runs standard-library `unittest` discovery for the named existing test directories; `all` selects every test directory. It requires Python 3.11+ and can re-execute a suitable `python3.x` found on PATH. The suite uses `unittest.TestCase`, temporary directories, and fakes for HF, CLI subprocesses, chains, and providers; no live wallets or model downloads are needed. There are no documentation-specific tests. Keep scratch experiments in `test/scratch/` and do not submit dependencies, caches, or build output.
