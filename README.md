# modelhub-archiver

`modelhub-archiver` is a Python 3.11 service that discovers eligible, popular public Hugging Face models and mirrors each pinned revision into the model hub. It invokes the separately installed `modelhub` CLI as a subprocess for every model-hub operation; it does not fork or reimplement that CLI.

It creates `.torrent` files but is **not** a BitTorrent client. Point an external seeding client at its watch directory. It supports Filecoin **Calibration** and registry writes on **Sepolia**, not Filecoin mainnet. It stores no blockchain private key: signing happens in the wallet behind each configured wallet RPC URL. Never put a seed phrase or private key in TOML, the environment, the image, or SQLite.

SQLite has one durable row for each `(repo, hf_commit)`. A new HF commit gets a new row and can get a new registry commit; a completed unchanged revision is skipped. All times and budget windows are UTC.

## Install and prepare

Use Python 3.11+ and Node 20+. Node is required by the CLI's Filecoin bridge. Install the service and the exact supported CLI revision:

```sh
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install .
python -m pip install "git+https://github.com/khaed1/claude@52fa7147737b82518e279953b16fff5dee46dcd4#subdirectory=modelhub-cli"
modelhub --version
modelhub-archiver --help
```

Live Filecoin uploads also need the Synapse SDK folder and Node dependencies required by the pinned CLI. Install that per the CLI documentation, then set `MODELHUB_SYNAPSE_DIR` to its directory before a live run. There is no separate archiver setting: the CLI reads this environment variable during `filecoin upload`.

Copy [`config/archiver.example.toml`](config/archiver.example.toml) to a private path, create the paths it names, and create a readable denylist file (an empty file is valid; a missing file stops the service):

```sh
install -d -m 0750 /var/lib/modelhub-archiver/data /var/lib/modelhub-archiver/watch
install -d -m 0750 /etc/modelhub-archiver
install -m 0640 /dev/null /etc/modelhub-archiver/denylist.txt
cp config/archiver.example.toml /etc/modelhub-archiver/archiver.toml
```

Before `--send`, replace every `REPLACE-...` chain value. The service refuses to send while one remains. With `pin.provider = "pinata"`, set the Pinata JWT at runtime in the environment variable selected by `pin.pinata_jwt_env`; it is not stored in TOML.

## Configuration reference

Every key is required: there are **no implicit defaults**. “Example” is the example TOML value, not an omitted-value default. Money and gas are integers in base units; sizes are integer bytes.

| Key | Type | Example | Meaning |
| --- | --- | --- | --- |
| `discovery.hf_api_url` | HTTP(S) URL | `https://huggingface.co/api/models` | HF model-list endpoint. |
| `discovery.sort` | `downloads` | `downloads` | Required HF sort. |
| `discovery.limit` | integer >= 1 | `20` | Candidates considered by an ordinary run. |
| `discovery.pipeline_tags` | string array | `["text-generation"]` | Require one tag; `[]` accepts any. |
| `discovery.min_downloads` | integer >= 0 | `10000` | Minimum HF downloads. |
| `discovery.max_bytes_per_repo` | integer >= 1 | `53687091200` | Reject a larger previewed repo. |
| `paths.data_dir` | path | `/var/lib/modelhub-archiver/data` | Revision files, manifests, torrents, and bundles. |
| `paths.database` | path | `/var/lib/modelhub-archiver/state.sqlite3` | SQLite state database. |
| `paths.denylist` | path | `/etc/modelhub-archiver/denylist.txt` | Reread repo denylist. |
| `paths.watch_dir` | path | `/var/lib/modelhub-archiver/watch` | Torrent handoff directory. |
| `torrent.trackers` | nonempty HTTP(S)/UDP URL array | `udp://tracker.opentrackr.org:1337/announce` | Trackers passed to `torrent create`. |
| `seeding.enabled` | boolean | `false` | Keep files and hand off torrents when true. |
| `cli.command` | command string | `modelhub` | Installed CLI program; may be `python -m modelhub_cli`. |
| `cli.timeout_seconds` | integer >= 1 | `86400` | Timeout for one CLI subprocess. |
| `filecoin.network` | `calibration` | `calibration` | Only supported Filecoin network. |
| `filecoin.parallel` | integer >= 1 | `4` | Required policy value; archive uploads use parallel 4. |
| `filecoin.https_mirrors` | boolean | `true` | Required policy value; archive uploads request HTTPS mirrors. |
| `filecoin.fund` | boolean | `false` | Permit a needed Calibration funding attempt after its deposit fits budget. |
| `pin.provider` | `kubo` or `pinata` | `kubo` | Bundle publisher. |
| `pin.kubo_api_url` | HTTP(S) URL | `http://127.0.0.1:5001` | Kubo endpoint. |
| `pin.pinata_api_url` | HTTP(S) URL | `https://api.pinata.cloud` | Pinata API base URL. |
| `pin.pinata_jwt_env` | environment-variable name | `PINATA_JWT` | Runtime Pinata JWT variable name. |
| `chains.calibration.wallet_rpc_url` | HTTP(S) URL or `REPLACE-...` | `REPLACE-WITH-CALIBRATION-WALLET-RPC-URL` | Calibration wallet/signing RPC. |
| `chains.calibration.read_rpc_url` | HTTP(S) URL or `REPLACE-...` | `REPLACE-WITH-CALIBRATION-READ-RPC-URL` | Calibration read endpoint, redacted from errors. |
| `chains.calibration.sender_address` | nonzero EVM address or `REPLACE-...` | `REPLACE-WITH-CALIBRATION-SENDER-ADDRESS` | Calibration wallet sender. |
| `chains.sepolia.wallet_rpc_url` | HTTP(S) URL or `REPLACE-...` | `REPLACE-WITH-SEPOLIA-WALLET-RPC-URL` | Sepolia wallet/signing RPC. |
| `chains.sepolia.read_rpc_url` | HTTP(S) URL or `REPLACE-...` | `REPLACE-WITH-SEPOLIA-READ-RPC-URL` | Sepolia registry read endpoint. |
| `chains.sepolia.sender_address` | nonzero EVM address or `REPLACE-...` | `REPLACE-WITH-SEPOLIA-SENDER-ADDRESS` | Sepolia wallet sender. |
| `chains.sepolia.registry_address` | nonzero EVM address or `REPLACE-...` | `REPLACE-WITH-REGISTRY-CONTRACT-ADDRESS` | Registry used for reads and CLI writes. |
| `chains.sepolia.relation` | `BASE` | `BASE` | Required configured relation; creation uses `BASE`. |
| `budgets.usdfc_per_month` | integer >= 0, USDFC base units | `5000000000000000000` | Calibration funding cap per UTC month. |
| `budgets.eth_gas_per_day` | integer >= 0, wei | `10000000000000000` | Sepolia gas cap per UTC day. |
| `budgets.bytes_per_day` | integer >= 0, bytes | `53687091200` | Download cap per UTC day. |
| `budgets.disk_high_water_bytes` | integer >= 0, bytes | `214748364800` | Managed-data high-water mark. |

`filecoin.parallel` and `filecoin.https_mirrors` stay explicit to show policy. This release uses `--parallel 4 --https-mirrors` for archive uploads.

## Commands and plan mode

Every command takes `--config FILE` before its subcommand:

```sh
modelhub-archiver --config /etc/modelhub-archiver/archiver.toml run
modelhub-archiver --config /etc/modelhub-archiver/archiver.toml run --send
modelhub-archiver --config /etc/modelhub-archiver/archiver.toml run --send --limit 2
modelhub-archiver --config /etc/modelhub-archiver/archiver.toml run --send --only HuggingFaceTB/SmolLM2-135M-Instruct
modelhub-archiver --config /etc/modelhub-archiver/archiver.toml run --send --only owner/model@0123456789abcdef0123456789abcdef01234567
modelhub-archiver --config /etc/modelhub-archiver/archiver.toml status
modelhub-archiver --config /etc/modelhub-archiver/archiver.toml report
modelhub-archiver --config /etc/modelhub-archiver/archiver.toml retry owner/model
modelhub-archiver --config /etc/modelhub-archiver/archiver.toml takedown owner/model
```

`run` without `--send` is plan mode. It discovers, checks the denylist and tombstones, and asks the CLI for HF import previews. It can record discovery, previews, size decisions, and refusals, but it does not download, create torrents, upload, pin, or write a registry. Review its JSON summary before a live `run --send`.

`--limit N` limits only new discovery; `--limit 0` resumes active rows without discovering candidates. `--only` accepts one or more `OWNER/NAME` values, optionally `@` a 40-character lowercase commit. `status` is tab-separated row state. `report` emits JSON rows, UTC timestamps, budget windows, and totals. `retry` re-arms only `FAILED`/`BLOCKED` rows and refuses denied/tombstoned repos. `takedown` creates a local tombstone.

Exit codes are 0 for completion, 1 for a runtime failure, 2 for usage/config/domain errors, 3 for a clean budget stop, and 4 when another process owns the SQLite run lock.

## Pipeline, state, and resume

State uses SQLite WAL plus append-only history/events. Each row records size, downloaded/uploaded bytes, torrent info hash, PieceCIDs, bundle CID, Filecoin and registry transaction hashes, costs, and sanitized last error. Every send writes a durable intent first.

| Last stage | Operation | Durable result / resume behavior |
| --- | --- | --- |
| `discovered` | Candidate selection. | Repo and pinned HF commit; preview next. |
| `previewed` | CLI preview then `hf import --download`. | Preview/size, download manifest, and verified `downloaded_bytes`. Licence, hash, gated/private, and size refusals are `REFUSED`, never bypassed. |
| `downloaded` | `torrent create --write-manifest`. | Torrent manifest and primary `info_hash`; with seeding enabled, atomically copy `.torrent` files to the watch directory. |
| `torrent` | Calibration plan and `filecoin upload --send --parallel 4 --https-mirrors --write-manifest`. | Upload event, uploaded bytes, PieceCIDs, funding transaction hashes, USDFC cost. |
| `filecoin` | `pin --bundle-out`, then Kubo/IPFS or Pinata publish. | CLI bundle CID only if returned publisher CID matches. |
| `pinned` | Read registry; create `archive/<owner>/<name>` with `BASE` if absent, then push using current head as parent. | Registry create/push hashes and gas. Saved hashes are receipt-checked, never resent. |
| `registered` | Verified cleanup. | `DONE`; delete the revision directory only when seeding is off. |

`ACTIVE` rows resume at their last completed stage after a crash. A new HF commit gets a distinct row; an unchanged `DONE` revision is skipped. `REFUSED`, `DENIED`, and `SKIPPED` are terminal. `FAILED` and `BLOCKED` require attention before `retry`.

## Budgets

The service checks these four caps before guarded work. Reaching one stops cleanly with exit 3, leaves the current row `ACTIVE`, and reports the budget. Open reservations survive crashes and count too.

| Cap | How it is counted | Plain limit |
| --- | --- | --- |
| `usdfc_per_month` | UTC calendar month; reserve a needed Filecoin deposit before `--fund`, then settle the actual recorded deposit. | No more Calibration USDFC base units than this cap per month. |
| `eth_gas_per_day` | UTC day; reserve estimated create/push fee, settle receipt cost (`gas_used × effective_gas_price`). | No more Sepolia wei than the cap per day. |
| `bytes_per_day` | UTC day; reserve and settle each pinned HF download's previewed total. | No more downloaded bytes than the cap per day. |
| `disk_high_water_bytes` | Current regular-file bytes under `data_dir` plus planned download, with enough filesystem free space. | Managed data must not exceed this byte mark. |

These are guardrails, not an external spending guarantee. The CLI has no hard USDFC maximum for funding and a wallet chooses its own gas fees; an actual gas receipt may exceed its estimate. Use dedicated Calibration and Sepolia accounts funded only within your own limits. Review `report` before and after live runs.

## Denylist, takedowns, seeding, and blocks

The denylist is one HF repo per line. Matching ignores case; it accepts `owner/name`, a Hugging Face URL, `archive/owner/name`, and `owner/*`. Blank lines and `#` comments are ignored. It is checked before download and registry publication.

For a takedown, add the repo to the denylist first, then tombstone it:

```sh
printf '%s\n' 'owner/model' >> /etc/modelhub-archiver/denylist.txt
modelhub-archiver --config /etc/modelhub-archiver/archiver.toml takedown owner/model
```

A tombstone prevents later re-archiving even if the denylist entry is removed. It is local state: it cannot remove a torrent, pin, Filecoin copy, or existing registry commit. A missing/unreadable denylist is a safety failure, never an empty denylist.

With `seeding.enabled = true`, verified torrents are atomically copied as `<infoHash>.torrent` to `paths.watch_dir`; configure an external client to watch that directory and seed the files in `data_dir`. The archiver never starts that client. It keeps completed revision files while seeding is enabled. With it disabled, it deletes a revision directory only after `registered` and a verified bundle CID; it does not remove watch files.

A CID mismatch is `BLOCKED` before registry publication. Fix Kubo or Pinata so it returns the CLI-generated bundle CID, then use `retry owner/model` and `run --send`; never substitute a CID. An unknown Filecoin or registry send outcome is also `BLOCKED`. First determine the external outcome. If a registry transaction hash was saved, a later live run receipt-checks it without re-sending. If an intent has no saved hash, recovery blocks it again: the current interface deliberately has no safe automatic clear/replay command. Do not delete SQLite events or fabricate transaction hashes.

## systemd and Docker

[`deploy/systemd/modelhub-archiver.service`](deploy/systemd/modelhub-archiver.service) runs one live pass; its timer starts it daily at 03:00 UTC with up to 15 minutes of delay. Ensure its user can read the TOML/denylist and write state, then install and enable:

```sh
sudo install -m 0644 deploy/systemd/modelhub-archiver.service /etc/systemd/system/modelhub-archiver.service
sudo install -m 0644 deploy/systemd/modelhub-archiver.timer /etc/systemd/system/modelhub-archiver.timer
sudo systemctl daemon-reload
sudo systemctl enable --now modelhub-archiver.timer
sudo systemctl status modelhub-archiver.timer
```

The unit runs `run --send`; plan and review before enabling it. `Persistent=true` runs a missed pass after boot; the database lock prevents overlap.

```sh
docker build -t modelhub-archiver .
docker run --rm \
  -v /etc/modelhub-archiver:/etc/modelhub-archiver:ro \
  -v /var/lib/modelhub-archiver:/var/lib/modelhub-archiver \
  modelhub-archiver --config /etc/modelhub-archiver/archiver.toml run
```

Make required Kubo/Synapse resources available inside a live container. For Pinata, pass the environment variable named by `pin.pinata_jwt_env` at runtime; never bake it into the image.

## Calibration/Sepolia e2e run

[`scripts/e2e_testnet.py`](scripts/e2e_testnet.py) uses two fixed public,
Apache-2.0 model revisions (`timm/mobilenetv3_small_100.lamb_in1k` and
`timm/resnet18.a1_in1k`), with a combined selected size below 1 GB. Its default
is a no-network plan. A live exercise checks that the configured wallet RPCs
identify Calibration (314159) and Sepolia (11155111), preflights both pinned
imports, then invokes the normal resumable archiver pipeline:

```sh
python3 -B scripts/e2e_testnet.py --config /secure/archiver.toml
python3 -B scripts/e2e_testnet.py --config /secure/archiver.toml --send
```

The live form needs the requester's own wallet RPC URLs, sender addresses,
registry address, and funding. It prints JSON stage timings plus model records
containing transaction hashes, the torrent info hash, PieceCIDs, and bundle
CID.

**It was not run by this project's authors.** Treat it as a live spend: inspect
its `--help`, configuration, and CLI JSON before use, and use dedicated
low-funded accounts within the configured caps.

## Development

The project is standard-library-only except for its lazy registry `web3` adapter and the external `modelhub-cli`. Run checks without bytecode:

```sh
python3 -B tools/check.py all
python3 -B -m pytest
python3 -B -m mypy --strict src
```

Tests use fakes for HTTP, the CLI, and chains; they do not use network, subprocesses, or sleeps. Put temporary scaffolding in `test/scratch/`.
