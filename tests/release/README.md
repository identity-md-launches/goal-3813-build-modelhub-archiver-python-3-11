# Release acceptance (offline)

`python3 -B tools/check.py release` runs these with the standard library only.

* `support.SubprocessTranscriptCase` reuses the scenario harness but replaces the CLI port
  with the production `SubprocessRunner` (command `python3.11 -m modelhub_cli`, split like
  a command line). Its `spawn` is fake: it answers each argv from the exact scenario
  transcript and prints the scripted JSON object on stdout with the scripted exit code.
  No child process, socket or sleep is used; `tearDown` checks that every CLI call was
  spawned with the program prefix, the configured timeout and the inherited environment.
* `test_scenarios_via_runner.py` re-runs every scenario class through that runner: all
  checkpoints, the four caps, denylist/takedown, licence refusal, wrong CID with no
  registry access, retention/cleanup, unchanged skip, new-revision parent, pending
  receipts and the labelled `api_key=` diagnostic regression.
* `test_transcript.py` checks the full spawn order and flags (pinned `@commit` download,
  trackers and the watch-folder copy, Calibration `--network calibration --parallel 4
  --https-mirrors --write-manifest` and wallet `--rpc-url`, pin bundle CID equality,
  Sepolia `repo create --relation BASE` then `commit push` with the head as parent), a
  nonzero exit carrying JSON (funding request, then one `--fund`), the persisted
  Filecoin manifest digest re-checked before pinning after a restart (changed or
  missing manifest blocks with no pin command, chain or publisher call), a wrong Kubo
  CID with no registry read or write, a pending push receipt with no second dispatch,
  the runner's JSON/redaction contract, that the labelled diagnostic regression runs
  and passes with no skip, and that no test file skips or expects failure.

All values are synthetic fixtures (`.invalid` endpoints, made-up CIDs and hashes); these
tests are not smoke checks of Hugging Face, Calibration, IPFS or Sepolia.
