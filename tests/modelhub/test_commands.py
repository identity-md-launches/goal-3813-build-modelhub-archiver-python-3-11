"""Every command and outcome, through FakeCliRunner, with JSON as the CLI source emits it."""

import dataclasses
import tempfile
from pathlib import Path
from unittest import TestCase

from modelhub_archiver.core.errors import AmbiguousOutcome, ArchiverError, CliRefusal
from modelhub_archiver.core.ports import CliResult
from modelhub_archiver.modelhub import commands as c
from modelhub_archiver.testing.fakes import Call, FakeCliRunner

REPO = "HuggingFaceTB/SmolLM2-135M-Instruct"
COMMIT = "12fd25f77366fa6b3b4b768ec3050bf629380bac"
SLUG = "archive/huggingfacetb/smollm2-135m-instruct"
RPC = "https://user:secret@wallet.example/rpc"
SENDER = "0x1111111111111111111111111111111111111111"
REGISTRY = "0x733E096Be00cD6c20ef0eE06258F4BF48fF3324b"
REPO_ID = "0x60b4db8204edba600219df0d07243a9edca6b897717d8c58a498263a15c878ee"
HEAD = "0xddde756aef17cf2c2f60ccbb9c4db08a9015566ed25297b49377bee8106f4756"
TX = "0x3b1573a7f86f3f4ee5823854fb8ade7a6d6eb10b4dd07e1376c60afdbb468b63"
CID = "bafkreiet5yke4muhclkxo224lv77imzbqmmjbhr6apd4ibzd3oshc4zyze"
PIECE = "bafkzcibd6adqmnyqgq6ubs5v5pahi3lvmyq7xbqmg2a5ur4ib4ggo4z2ahhwvaq"
SHA = "ab" * 32
INFO_HASH = "c71b62554f5ffc78567a896f359d8356d6b62e3c"


def ok(body):
    return CliResult(0, body, "")


def err(message, code=1, body=None):
    return CliResult(code, body, f"some progress line\nerror: {message}\n")


def hf_json(**extra):
    body = {
        "ok": True, "repo": REPO, "revision": "main", "commit": COMMIT,
        "license": "apache-2.0", "gated": False, "slug": SLUG,
        "source": f"https://huggingface.co/{REPO}/tree/{COMMIT}", "files": 16,
        "totalBytes": 272000000,
        "builds": [{"id": "main", "format": "safetensors", "files": 15,
                    "sizeBytes": 271990000}],
        "downloaded": False,
    }
    body.update(extra)
    return body


def plan_json():
    return {
        "network": "calibration", "chainId": 314159, "copies": 2,
        "shards": [{"label": "main/model.safetensors", "sizeBytes": 1000, "sha256": SHA},
                   {"label": "main/config.json", "sizeBytes": 200, "sha256": SHA}],
        "totalBytes": 1200,
    }


def file_json(label, complete=True):
    return {
        "label": label, "pieceCid": PIECE, "size": 1000, "complete": complete,
        "requestedCopies": 2,
        "copies": [{"providerId": "9", "dataSetId": "12", "pieceId": "3", "role": "primary",
                    "retrievalUrl": "https://sp.example/piece/" + PIECE},
                   {"providerId": 2, "dataSetId": 7, "pieceId": 0, "role": "secondary",
                    "retrievalUrl": None}][: 2 if complete else 1],
        "failedAttempts": [] if complete else [
            {"providerId": "2", "role": "secondary", "error": "timeout"}],
    }


def upload_json(written="/data/m.fil.json", **extra):
    body = {"ok": True, "sent": True, **plan_json(), "payer": SENDER, "fundingTx": None,
            "files": [file_json("main/model.safetensors"), file_json("main/config.json")],
            "writtenManifest": written, "writtenManifestSha256": SHA}
    body.update(extra)
    return body


class Base(TestCase):
    def setUp(self):
        self.cli = FakeCliRunner()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.manifest = self.dir / "m.json"
        self.files = self.dir / "files"

    def assert_args(self, args, timeout, index=0):
        self.assertEqual(self.cli.calls[index], Call("run", (tuple(args), timeout)))


class HfImportTests(Base):
    def test_preview_arguments_and_result(self):
        self.cli.queue(["hf", "import"], ok(hf_json()))
        result = c.hf_import_preview(self.cli, REPO, timeout=60)
        self.assert_args(["hf", "import", REPO], 60)
        self.assertEqual(result.commit, COMMIT)
        self.assertEqual(result.slug, SLUG)
        self.assertEqual(result.total_bytes, 272000000)
        self.assertEqual(result.license, "apache-2.0")
        self.assertFalse(result.gated)
        self.assertEqual(result.builds, (c.HfBuild("main", "safetensors", 15, 271990000, None),))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            result.commit = "x"

    def test_preview_with_revision_and_max_bytes(self):
        body = hf_json(revision="v1.0")
        body["builds"][0]["quantization"] = "Q4_K_M"
        self.cli.queue(["hf", "import"], ok(body))
        result = c.hf_import_preview(self.cli, REPO, timeout=5, revision="v1.0", max_bytes=10**9)
        self.assert_args(["hf", "import", REPO + "@v1.0", "--max-bytes", "1000000000"], 5)
        self.assertEqual(result.builds[0].quantization, "Q4_K_M")

    def test_download_arguments_and_result(self):
        out_dir, manifest = self.dir / "files", self.dir / "m.json"
        body = hf_json(downloaded=True, outDir=str(out_dir), fetched=14, kept=2,
                       manifest=str(manifest), manifestSha256=SHA, hfSha256Matched=1,
                       blobIdMatched=15, ignoredLocalFiles=["old.bin"])
        self.cli.queue(["hf", "import", f"{REPO}@{COMMIT}"], ok(body))
        result = c.hf_import_download(self.cli, REPO, COMMIT, out_dir=out_dir,
                                      manifest_out=manifest, timeout=3600, max_bytes=5)
        self.assert_args(["hf", "import", f"{REPO}@{COMMIT}", "--max-bytes", "5",
                          "--out-dir", str(out_dir), "--manifest-out", str(manifest),
                          "--download"], 3600)
        self.assertEqual((result.out_dir, result.manifest), (out_dir, manifest))
        self.assertEqual((result.fetched, result.kept), (14, 2))
        self.assertEqual((result.hf_sha256_matched, result.blob_id_matched), (1, 15))
        self.assertEqual(result.manifest_sha256, SHA)
        self.assertEqual(result.ignored_local_files, ("old.bin",))
        self.assertEqual(result.commit, COMMIT)
        self.assertNotIn("--allow-license", self.cli.calls[0].args[0])

    def test_download_must_be_pinned_to_a_full_commit(self):
        for commit in ("main", COMMIT[:12], COMMIT.upper(), ""):
            with self.subTest(commit=commit), self.assertRaises(ValueError):
                c.hf_import_download(self.cli, REPO, commit, out_dir=self.files,
                                     manifest_out=self.manifest, timeout=1)
        self.assertEqual(self.cli.calls, [])

    def test_download_of_another_commit_is_a_failure(self):
        body = hf_json(downloaded=True, commit="0" * 40, outDir="/o", fetched=1, kept=0,
                       manifest="/m", manifestSha256=SHA, hfSha256Matched=1, blobIdMatched=0)
        self.cli.queue(["hf"], ok(body))
        with self.assertRaises(c.CliFailure):
            c.hf_import_download(self.cli, REPO, COMMIT, out_dir=self.files,
                                 manifest_out=self.manifest, timeout=1)

    def test_refusals_carry_the_cli_reason(self):
        cases = {
            "licence": "licence 'other:custom' is not in the allowlist; read its terms and "
                       "pass --allow-license other if it allows redistribution",
            "hash": "model.safetensors does not match Hugging Face's hash; deleted",
            "gated": f"{REPO} is gated or private: set HF_TOKEN and accept its terms on "
                     "Hugging Face",
            "private": f"{REPO} is private; only public models are archived",
            "disabled": f"{REPO} is disabled on Hugging Face; not archived",
            "max-bytes": f"{REPO}@{COMMIT[:12]} is 9 bytes, over --max-bytes 5",
        }
        for kind, message in cases.items():
            for download in (False, True):
                with self.subTest(kind=kind, download=download):
                    self.cli.queue(["hf", "import"], err(message))
                    with self.assertRaises(CliRefusal) as error:
                        if download:
                            c.hf_import_download(self.cli, REPO, COMMIT, out_dir=self.files,
                                                 manifest_out=self.manifest, timeout=1)
                        else:
                            c.hf_import_preview(self.cli, REPO, timeout=1)
                    self.assertIsInstance(error.exception, c.Refusal)
                    self.assertEqual(error.exception.kind, kind)
                    self.assertEqual(error.exception.reason, message)

    def test_other_hash_refusals(self):
        for message in ("model.safetensors changed on disk after it was verified",
                        "a.bin is larger than Hugging Face says"):
            self.cli.queue(["hf"], err(message))
            with self.assertRaises(c.Refusal) as error:
                c.hf_import_download(self.cli, REPO, COMMIT, out_dir=self.files,
                                     manifest_out=self.manifest, timeout=1)
            self.assertEqual(error.exception.kind, "hash")

    def test_plain_failure(self):
        self.cli.queue(["hf"], err("cannot reach https://huggingface.co: ConnectTimeout"))
        with self.assertRaises(c.CliFailure) as error:
            c.hf_import_preview(self.cli, REPO, timeout=1)
        self.assertEqual(error.exception.exit_code, 1)
        self.assertEqual(error.exception.reason,
                         "cannot reach https://huggingface.co: ConnectTimeout")
        self.assertEqual(error.exception.command, "hf import")
        self.assertNotIsInstance(error.exception, (CliRefusal, AmbiguousOutcome))
        self.assertIsInstance(error.exception, ArchiverError)

    def test_missing_or_malformed_json_without_send_is_a_plain_failure(self):
        bodies = [None, [], {"ok": True}, hf_json(commit="short"), hf_json(totalBytes="1"),
                  hf_json(downloaded=True), hf_json(builds=[1]), hf_json(gated="no"),
                  hf_json(ok=False), hf_json(files=-1), hf_json(files=True)]
        for body in bodies:
            with self.subTest(body=body):
                self.cli.queue(["hf"], ok(body))
                with self.assertRaises(c.CliFailure) as error:
                    c.hf_import_preview(self.cli, REPO, timeout=1)
                self.assertIn("malformed JSON", error.exception.reason)

    def test_timeout_is_ambiguous(self):
        self.cli.queue(["hf"], TimeoutError())
        with self.assertRaises(AmbiguousOutcome) as error:
            c.hf_import_download(self.cli, REPO, COMMIT, out_dir=self.files,
                                 manifest_out=self.manifest, timeout=77)
        self.assertIsInstance(error.exception, c.CliAmbiguous)
        self.assertTrue(error.exception.timed_out)
        self.assertFalse(error.exception.sent)
        self.assertIn("77 s", error.exception.reason)

    def test_program_that_cannot_start_is_a_plain_failure(self):
        self.cli.queue(["hf"], FileNotFoundError("cannot start modelhub"))
        with self.assertRaises(c.CliFailure) as error:
            c.hf_import_preview(self.cli, REPO, timeout=1)
        self.assertIsNone(error.exception.exit_code)

    def test_repo_ids_cannot_smuggle_options(self):
        for repo in ("--allow-license=other/x", "-x/y", "a", "a/b/c", "a/b@main", "a/..b",
                     "a b/c", ""):
            with self.subTest(repo=repo), self.assertRaises(ValueError):
                c.hf_import_preview(self.cli, repo, timeout=1)
        with self.assertRaises(ValueError):
            c.hf_import_preview(self.cli, REPO, timeout=1, revision="--download")
        with self.assertRaises(ValueError):
            c.hf_import_preview(self.cli, REPO, timeout=1, max_bytes=-1)
        self.assertEqual(self.cli.calls, [])


class TorrentTests(Base):
    def body(self, out):
        return {
            "ok": True, "manifest": str(self.manifest),
            "torrents": [{
                "id": "main", "infoHash": INFO_HASH, "name": "smollm2-135m-instruct-main",
                "multiFile": True, "pieceLength": 262144, "pieces": 1040,
                "sizeBytes": 272000000,
                "magnet": f"magnet:?xt=urn:btih:{INFO_HASH}&dn=x&tr=udp%3A%2F%2Ft",
                "torrent": str(out / "main.torrent"),
            }],
            "writtenManifest": str(self.dir / "m.bt.json"), "writtenManifestSha256": SHA,
        }

    def create(self, trackers=("udp://tracker.opentrackr.org:1337/announce",
                               "https://t.example/announce")):
        return c.torrent_create(self.cli, self.manifest, self.files, out_dir=self.dir / "t",
                                write_manifest=self.dir / "m.bt.json", trackers=trackers,
                                timeout=600)

    def test_arguments_and_result(self):
        out = self.dir / "t"
        self.cli.queue(["torrent", "create"], ok(self.body(out)))
        result = self.create()
        self.assert_args(["torrent", "create", str(self.manifest), str(self.files),
                          "--out-dir", str(out),
                          "--tracker", "udp://tracker.opentrackr.org:1337/announce",
                          "--tracker", "https://t.example/announce",
                          "--write-manifest", str(self.dir / "m.bt.json")], 600)
        self.assertEqual(len(result.torrents), 1)
        torrent = result.torrents[0]
        self.assertEqual(torrent.info_hash, INFO_HASH)
        self.assertEqual(torrent.torrent, out / "main.torrent")
        self.assertEqual((torrent.pieces, torrent.piece_length), (1040, 262144))
        self.assertTrue(torrent.multi_file)
        self.assertEqual(result.written_manifest, self.dir / "m.bt.json")
        self.assertEqual(result.written_manifest_sha256, SHA)
        self.assertEqual(result.manifest, self.manifest)

    def test_no_trackers(self):
        self.cli.queue(["torrent"], ok(self.body(self.dir / "t")))
        self.create(trackers=())
        self.assertNotIn("--tracker", self.cli.calls[0].args[0])

    def test_failure_malformed_and_timeout(self):
        self.cli.queue(["torrent"], err("main/model.safetensors: sha256 differs from the manifest"))
        with self.assertRaises(c.CliFailure) as error:
            self.create()
        self.assertIn("sha256 differs", error.exception.reason)
        body = self.body(self.dir / "t")
        del body["writtenManifest"]
        self.cli.queue(["torrent"], ok(body))
        with self.assertRaises(c.CliFailure):
            self.create()
        body = self.body(self.dir / "t")
        body["torrents"][0]["infoHash"] = "zz"
        self.cli.queue(["torrent"], ok(body))
        with self.assertRaises(c.CliFailure):
            self.create()
        self.cli.queue(["torrent"], TimeoutError())
        with self.assertRaises(c.CliAmbiguous):
            self.create()
        self.cli.queue(["torrent"], CliResult(2, None, "usage: modelhub torrent create\n"))
        with self.assertRaises(c.CliFailure) as error:
            self.create()
        self.assertEqual(error.exception.exit_code, 2)

    def test_bad_tracker_is_rejected_before_running(self):
        with self.assertRaises(ValueError):
            self.create(trackers=("--web-seed",))
        self.assertEqual(self.cli.calls, [])


class FilecoinTests(Base):
    def send(self, **kwargs):
        return c.filecoin_upload_send(
            self.cli, self.manifest, self.files, write_manifest=self.dir / "m.fil.json",
            rpc_url=RPC, sender=SENDER, timeout=86400, **kwargs)

    def send_args(self, *tail):
        return ["filecoin", "upload", str(self.manifest), str(self.files),
                "--network", "calibration", "--send", "--parallel", "4", "--https-mirrors",
                "--write-manifest", str(self.dir / "m.fil.json"),
                "--rpc-url", RPC, "--from", SENDER, *tail]

    def test_dry_run_arguments_and_result(self):
        self.cli.queue(["filecoin", "upload"], ok({"ok": True, "sent": False, **plan_json()}))
        plan = c.filecoin_upload_preview(self.cli, self.manifest, self.files, timeout=900)
        self.assert_args(["filecoin", "upload", str(self.manifest), str(self.files),
                          "--network", "calibration", "--dry-run"], 900)
        self.assertEqual((plan.network, plan.chain_id, plan.copies), ("calibration", 314159, 2))
        self.assertEqual(plan.total_bytes, 1200)
        self.assertEqual(plan.shards[1], c.FilecoinShard("main/config.json", 200, SHA))

    def test_dry_run_failure_and_malformed(self):
        self.cli.queue(["filecoin"], err("the manifest has no shards to upload"))
        with self.assertRaises(c.CliFailure):
            c.filecoin_upload_preview(self.cli, self.manifest, self.files, timeout=1)
        self.cli.queue(["filecoin"], ok({"ok": True, "sent": True, **plan_json()}))
        with self.assertRaises(c.CliFailure):
            c.filecoin_upload_preview(self.cli, self.manifest, self.files, timeout=1)

    def test_mainnet_is_out_of_scope(self):
        with self.assertRaises(ValueError):
            c.filecoin_upload_preview(self.cli, self.manifest, self.files, timeout=1,
                                      network="mainnet")
        with self.assertRaises(ValueError):
            self.send(network="mainnet")
        self.assertEqual(self.cli.calls, [])

    def test_send_arguments_and_result(self):
        self.cli.queue(["filecoin", "upload"], ok(upload_json(str(self.dir / "m.fil.json"))))
        result = self.send()
        self.assert_args(self.send_args(), 86400)
        self.assertEqual(result.piece_cids, (PIECE, PIECE))
        self.assertEqual(result.written_manifest, self.dir / "m.fil.json")
        self.assertEqual(result.written_manifest_sha256, SHA)
        self.assertEqual(result.payer, SENDER)
        self.assertIsNone(result.funding_tx)
        self.assertEqual(result.incomplete, ())
        self.assertEqual(result.total_bytes, 1200)
        first = result.files[0]
        self.assertTrue(first.complete)
        self.assertEqual((first.size_bytes, first.requested_copies, first.failed_attempts),
                         (1000, 2, 0))
        self.assertEqual(first.copies[0], c.FilecoinCopy(
            "9", "12", "3", "primary", "https://sp.example/piece/" + PIECE))
        self.assertEqual(first.copies[1], c.FilecoinCopy("2", "7", "0", "secondary", None))

    def test_send_with_fund_and_synapse_dir(self):
        self.cli.queue(["filecoin"], ok(upload_json(fundingTx=TX)))
        result = self.send(fund=True, synapse_dir=self.dir / "synapse")
        self.assert_args(self.send_args("--synapse-dir", str(self.dir / "synapse"), "--fund"),
                         86400)
        self.assertEqual(result.funding_tx, TX)

    def test_send_without_fund_never_passes_the_flag(self):
        self.cli.queue(["filecoin"], ok(upload_json()))
        self.send(https_mirrors=False, parallel=2)
        args = self.cli.calls[0].args[0]
        self.assertNotIn("--fund", args)
        self.assertNotIn("--https-mirrors", args)
        self.assertEqual(args[args.index("--parallel") + 1], "2")

    def test_funding_needed_gives_the_deposit_in_base_units(self):
        body = {"ok": False, "sent": False, **plan_json(),
                "funding": {"depositUSDFCBaseUnits": "1500000000000000",
                            "includesApproval": True}}
        message = ("the payer's Filecoin Pay account needs a deposit of 0.0015 USDFC and the "
                   "Warm Storage operator approval; nothing was uploaded. Re-run with --fund "
                   "to allow it.")
        self.cli.queue(["filecoin"], err(message, body=body))
        with self.assertRaises(c.FundingNeeded) as error:
            self.send()
        self.assertEqual(error.exception.deposit_base_units, 1500000000000000)
        self.assertTrue(error.exception.includes_approval)
        self.assertNotIsInstance(error.exception, AmbiguousOutcome)
        body["funding"] = {"depositUSDFCBaseUnits": 7, "includesApproval": False}
        self.cli.queue(["filecoin"], err(message, body=body))
        with self.assertRaises(c.FundingNeeded) as error:
            self.send()
        self.assertEqual(error.exception.deposit_base_units, 7)
        self.assertFalse(error.exception.includes_approval)

    def test_funding_needed_with_an_unreadable_amount_is_a_plain_failure(self):
        for funding in ({}, {"depositUSDFCBaseUnits": "1.5"}, {"depositUSDFCBaseUnits": -1}, []):
            body = {"ok": False, "sent": False, **plan_json(), "funding": funding}
            self.cli.queue(["filecoin"], err("needs a deposit; nothing was uploaded", body=body))
            with self.subTest(funding=funding), self.assertRaises(c.CliFailure):
                self.send()

    def test_incomplete_upload_carries_the_result(self):
        body = upload_json(ok=False, incomplete=["main/config.json"], writtenManifest=None,
                           note="not all requested copies were made; the manifest was not written")
        del body["writtenManifestSha256"]
        body["files"][1] = file_json("main/config.json", complete=False)
        self.cli.queue(["filecoin"], CliResult(1, body, ""))
        with self.assertRaises(c.IncompleteUpload) as error:
            self.send()
        result = error.exception.result
        self.assertEqual(result.incomplete, ("main/config.json",))
        self.assertIsNone(result.written_manifest)
        self.assertEqual(result.piece_cids, (PIECE, PIECE))
        self.assertFalse(result.files[1].complete)
        self.assertEqual(result.files[1].failed_attempts, 1)

    def test_send_outcomes_that_may_have_spent_are_ambiguous(self):
        outcomes = [
            err("Filecoin upload failed: 1 upload(s) failed: main/x: is required to send"),
            err("the Filecoin bridge exited with code 1 and no result"),
            err("some new message"),
            CliResult(1, None, ""),
            CliResult(130, None, "error: interrupted\n"),
            ok(None),
            ok({"ok": True, "sent": True}),
            ok(upload_json(writtenManifest=None)),
            ok(upload_json(files=[file_json("main/model.safetensors")])),
            ok(upload_json(ok=False)),
            CliResult(1, upload_json(), "error: odd\n"),
            CliResult(1, {"ok": False, "sent": True}, ""),
            TimeoutError(),
        ]
        for outcome in outcomes:
            with self.subTest(outcome=outcome):
                self.cli.queue(["filecoin"], outcome)
                with self.assertRaises(AmbiguousOutcome) as error:
                    self.send()
                self.assertTrue(error.exception.sent)
                self.assertEqual(error.exception.timed_out, isinstance(outcome, TimeoutError))
                self.assertNotIn("secret", str(error.exception))

    def test_send_refused_before_anything_left_is_a_plain_failure(self):
        messages = [
            "--from (or MODELHUB_FROM) is required to send",
            "Node.js (node, version 20 or later) is required to send",
            "--rpc-url must be an http(s) URL",
            "/s has no node_modules/@filoz/synapse-sdk; run `npm install @filoz/synapse-sdk@3 "
            "viem` there",
            "main/model.safetensors: sha256 differs from the manifest",
        ]
        for message in messages:
            with self.subTest(message=message):
                self.cli.queue(["filecoin"], err(message))
                with self.assertRaises(c.CliFailure) as error:
                    self.send()
                self.assertEqual(error.exception.reason, message)
        self.cli.queue(["filecoin"], CliResult(2, None, "usage: ...\nmodelhub: error: bad\n"))
        with self.assertRaises(c.CliFailure):
            self.send()

    def test_send_needs_a_wallet_rpc_and_an_address(self):
        for kwargs in ({"rpc_url": "0xkey"}, {"sender": "me"}, {"parallel": 0},
                       {"rpc_url": "--fund"}):
            call = {"write_manifest": self.manifest, "rpc_url": RPC, "sender": SENDER,
                    "timeout": 1, **kwargs}
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                c.filecoin_upload_send(self.cli, self.manifest, self.files, **call)
        self.assertEqual(self.cli.calls, [])


class PinTests(Base):
    def test_bundle_arguments_and_result(self):
        self.cli.queue(["pin"], ok({"manifestCID": CID, "provider": "dry-run",
                                    "published": False}))
        result = c.pin_bundle(self.cli, self.manifest, bundle_out=self.dir / "bundle.json",
                              timeout=120)
        self.assert_args(["pin", str(self.manifest), "--provider", "dry-run",
                          "--bundle-out", str(self.dir / "bundle.json")], 120)
        self.assertEqual(result, c.PinResult(CID, "dry-run", False))

    def test_bundle_with_readme(self):
        self.cli.queue(["pin"], ok({"manifestCID": CID, "provider": "dry-run",
                                    "published": False}))
        c.pin_bundle(self.cli, self.manifest, bundle_out=self.dir / "b",
                     readme=self.files / "README.md", timeout=1)
        self.assert_args(["pin", str(self.manifest), "--provider", "dry-run", "--readme",
                          str(self.files / "README.md"), "--bundle-out", str(self.dir / "b")], 1)

    def test_bundle_failures(self):
        self.cli.queue(["pin"], err("pin file error: [Errno 17] File exists: 'bundle.json'"))
        with self.assertRaises(c.CliFailure) as error:
            c.pin_bundle(self.cli, self.manifest, bundle_out=self.dir / "b", timeout=1)
        self.assertIn("File exists", error.exception.reason)
        for body in (None, {"manifestCID": CID, "provider": "dry-run", "published": True},
                     {"manifestCID": "", "provider": "dry-run", "published": False},
                     {"manifestCID": CID, "provider": "ipfs", "published": False}):
            self.cli.queue(["pin"], ok(body))
            with self.subTest(body=body), self.assertRaises(c.CliFailure):
                c.pin_bundle(self.cli, self.manifest, bundle_out=self.dir / "b", timeout=1)

    def test_ipfs_arguments_and_result(self):
        self.cli.queue(["pin"], ok({"manifestCID": "ipfs://" + CID, "provider": "ipfs",
                                    "published": True}))
        result = c.pin_ipfs(self.cli, self.manifest, endpoint="http://127.0.0.1:5001",
                            timeout=300)
        self.assert_args(["pin", str(self.manifest), "--provider", "ipfs",
                          "--endpoint", "http://127.0.0.1:5001", "--send"], 300)
        self.assertEqual(result, c.PinResult("ipfs://" + CID, "ipfs", True))
        self.assertEqual(c.bare_cid(result.manifest_cid), CID)
        self.assertEqual(c.bare_cid(CID), CID)

    def test_ipfs_ambiguous_and_plain_outcomes(self):
        def pin():
            return c.pin_ipfs(self.cli, self.manifest, endpoint="http://k:5001", timeout=9,
                              readme=self.dir / "README.md")
        for outcome in (err("upload failed: HTTPConnectionPool(host='k', port=5001)"),
                        err("provider returned a different transaction id"),
                        ok(None), ok({"manifestCID": CID, "provider": "ipfs",
                                      "published": False}), TimeoutError()):
            self.cli.queue(["pin"], outcome)
            with self.subTest(outcome=outcome), self.assertRaises(AmbiguousOutcome):
                pin()
        for message in ("pin file error: [Errno 2] No such file or directory: 'README.md'",
                        "expected an HTTP(S) endpoint without credentials, query or fragment",
                        "invalid JSON in m.json: Expecting value"):
            self.cli.queue(["pin"], err(message))
            with self.subTest(message=message), self.assertRaises(c.CliFailure):
                pin()
        with self.assertRaises(ValueError):
            c.pin_ipfs(self.cli, self.manifest, endpoint="--send", timeout=1)


class RegistryTests(Base):
    def preview_json(self, method, **extra):
        return {"sent": False, "to": REGISTRY, "method": method, "data": "0x1234abcd", **extra}

    def sent_json(self, method, **extra):
        return {"sent": True, "to": REGISTRY, "method": method, "txHash": TX, **extra}

    def test_repo_create_preview(self):
        self.cli.queue(["repo", "create"], ok(self.preview_json("createRepo", repoId=REPO_ID)))
        result = c.repo_create_preview(self.cli, SLUG, timeout=30)
        self.assert_args(["repo", "create", "--slug", SLUG, "--relation", "BASE", "--dry-run"], 30)
        self.assertEqual(result, c.RegistryTx(False, REGISTRY, "createRepo", "0x1234abcd",
                                              None, REPO_ID))

    def test_repo_create_send(self):
        self.cli.queue(["repo", "create"], ok(self.sent_json("createRepo", repoId=REPO_ID)))
        result = c.repo_create_send(self.cli, SLUG, rpc_url=RPC, sender=SENDER, timeout=120,
                                    registry=REGISTRY)
        self.assert_args(["repo", "create", "--slug", SLUG, "--relation", "BASE",
                          "--rpc-url", RPC, "--from", SENDER, "--registry", REGISTRY,
                          "--send"], 120)
        self.assertEqual(result, c.RegistryTx(True, REGISTRY, "createRepo", None, TX, REPO_ID))

    def test_commit_push_preview(self):
        self.cli.queue(["commit", "push"], ok(self.preview_json("pushCommit")))
        result = c.commit_push_preview(self.cli, REPO_ID, c.ZERO_BYTES32, CID, timeout=30,
                                       registry=REGISTRY)
        self.assert_args(["commit", "push", "--repo-id", REPO_ID,
                          "--parent-hash", "0x" + "0" * 64, "--manifest-cid", CID,
                          "--registry", REGISTRY, "--dry-run"], 30)
        self.assertEqual(result, c.RegistryTx(False, REGISTRY, "pushCommit", "0x1234abcd",
                                              None, None))

    def test_commit_push_send_with_the_head_as_parent(self):
        self.cli.queue(["commit", "push"], ok(self.sent_json("pushCommit")))
        result = c.commit_push_send(self.cli, REPO_ID, HEAD, CID, rpc_url=RPC, sender=SENDER,
                                    timeout=120)
        self.assert_args(["commit", "push", "--repo-id", REPO_ID, "--parent-hash", HEAD,
                          "--manifest-cid", CID, "--rpc-url", RPC, "--from", SENDER,
                          "--send"], 120)
        self.assertEqual(result.tx_hash, TX)
        self.assertTrue(result.sent)
        self.assertIsNone(result.data)

    def senders(self):
        return (
            lambda: c.repo_create_send(self.cli, SLUG, rpc_url=RPC, sender=SENDER, timeout=5),
            lambda: c.commit_push_send(self.cli, REPO_ID, HEAD, CID, rpc_url=RPC,
                                       sender=SENDER, timeout=5),
        )

    def test_send_outcomes_that_may_have_reached_the_wallet_are_ambiguous(self):
        outcomes = [
            err("Chain operation failed; check inputs, verified ABI, RPC and wallet. "
                "A wallet request may have completed; inspect it before retrying."),
            err("Wallet request failed; inspect the wallet before retrying."),
            err("Wallet returned malformed hex data."),
            err("handler returned a non-integer status"),
            CliResult(1, None, ""),
            ok(None),
            ok("0xabc"),
            ok({"sent": True, "to": REGISTRY, "method": "createRepo"}),
            ok({"sent": True, "to": REGISTRY, "method": "pushCommit", "txHash": "0x12"}),
            ok({"sent": False, "to": REGISTRY, "method": "pushCommit", "data": "0x"}),
            CliResult(1, self.sent_json("pushCommit"), ""),
            TimeoutError(),
        ]
        for send in self.senders():
            for outcome in outcomes:
                with self.subTest(outcome=outcome):
                    self.cli.queue([], outcome)
                    with self.assertRaises(AmbiguousOutcome) as error:
                        send()
                    self.assertIsInstance(error.exception, c.CliAmbiguous)
                    self.assertTrue(error.exception.sent)
                    self.assertNotIn("secret", str(error.exception))

    def test_send_refused_before_the_wallet_is_a_plain_failure(self):
        messages = [
            "Preflight refused, nothing was sent: the contract would revert with "
            "SlugTaken().",
            f"stale --parent-hash {HEAD}: current head is {REPO_ID}",
            f"repo {REPO_ID} does not exist on the target registry",
            "repo has no commits yet: the first commit must use --parent-hash 0x00",
            "A sender is required to send (--from or MODELHUB_FROM).",
            "An RPC URL is required (--rpc-url or MODELHUB_RPC_URL).",
            "RPC URL must be an HTTP(S) endpoint.",
            "RPC chain must be Ethereum Sepolia (11155111).",
            "No deployed code at effective ModelRegistry address.",
        ]
        for send in self.senders():
            for message in messages:
                with self.subTest(message=message):
                    self.cli.queue([], err(message))
                    with self.assertRaises(c.CliFailure) as error:
                        send()
                    self.assertEqual(error.exception.reason, message)
                    self.assertEqual(error.exception.exit_code, 1)
            self.cli.queue([], CliResult(2, None, "modelhub repo create: error: argument\n"))
            with self.assertRaises(c.CliFailure):
                send()

    def test_preview_failures_are_plain(self):
        self.cli.queue(["repo"], err("slug must be 3 to 96 characters"))
        with self.assertRaises(c.CliFailure):
            c.repo_create_preview(self.cli, SLUG, timeout=1)
        self.cli.queue(["commit"], ok(self.sent_json("pushCommit")))
        with self.assertRaises(c.CliFailure):
            c.commit_push_preview(self.cli, REPO_ID, HEAD, CID, timeout=1)
        self.cli.queue(["repo"], ok(self.preview_json("createRepo")))
        with self.assertRaises(c.CliFailure):
            c.repo_create_preview(self.cli, SLUG, timeout=1)
        self.cli.queue(["repo"], ok(self.preview_json("pushCommit", repoId=REPO_ID)))
        with self.assertRaises(c.CliFailure):
            c.repo_create_preview(self.cli, SLUG, timeout=1)
        self.cli.queue(["commit"], TimeoutError())
        with self.assertRaises(c.CliAmbiguous) as error:
            c.commit_push_preview(self.cli, REPO_ID, HEAD, CID, timeout=1)
        self.assertFalse(error.exception.sent)

    def test_arguments_are_checked_before_running(self):
        bad = [
            lambda: c.repo_create_preview(self.cli, "huggingfacetb/x", timeout=1),
            lambda: c.repo_create_preview(self.cli, "archive/Owner/Name", timeout=1),
            lambda: c.repo_create_send(self.cli, SLUG, rpc_url="ws://x", sender=SENDER, timeout=1),
            lambda: c.repo_create_send(self.cli, SLUG, rpc_url=RPC, sender="0x12", timeout=1),
            lambda: c.repo_create_send(self.cli, SLUG, rpc_url=RPC, sender=SENDER, timeout=1,
                                       registry="registry"),
            lambda: c.commit_push_preview(self.cli, "0x12", HEAD, CID, timeout=1),
            lambda: c.commit_push_preview(self.cli, REPO_ID, "head", CID, timeout=1),
            lambda: c.commit_push_preview(self.cli, REPO_ID, HEAD, "--send", timeout=1),
            lambda: c.commit_push_send(self.cli, REPO_ID, HEAD, "", rpc_url=RPC, sender=SENDER,
                                       timeout=1),
        ]
        for call in bad:
            with self.assertRaises(ValueError):
                call()
        self.assertEqual(self.cli.calls, [])

    def test_no_function_takes_a_key(self):
        import inspect
        for name in c.__all__:
            item = getattr(c, name)
            if inspect.isfunction(item):
                for parameter in inspect.signature(item).parameters:
                    self.assertNotIn("key", parameter.lower())
                    self.assertNotIn("secret", parameter.lower())
