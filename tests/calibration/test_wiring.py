"""The JSON-RPC reader against a fake opener, and the production wiring with fakes."""

import json
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from modelhub_archiver.adapters.calibration import (
    ACCOUNTS, BALANCE_OF, FILECOIN_PAY_ADDRESS, TRANSFER_TOPIC, USDFC_ADDRESS,
    JsonRpcCalibration, LazyCalibration, PayAccount, ReadFailed,
)
from modelhub_archiver.adapters.http import HttpResponse, TransportError
from modelhub_archiver.core.model import Stage
from modelhub_archiver.state import Budget
from modelhub_archiver.storage import FilecoinStep
from tests.pipeline.support import A, REPO, SENDER, PipelineCase

from .fakes import FakeCalibration

PAYER = "0x" + "ab" * 20
URL = "https://read.example/rpc"


def word(value: int | str) -> str:
    if isinstance(value, str):
        return value.lower().removeprefix("0x").rjust(64, "0")
    return format(value, "064x")


class FakeOpener:
    def __init__(self, *results: object) -> None:
        self.results = list(results)
        self.bodies: list[dict[str, object]] = []
        self.urls: list[str] = []

    def __call__(self, request, timeout):  # type: ignore[no-untyped-def]
        self.urls.append(request.full_url)
        self.bodies.append(json.loads(request.data))
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        if isinstance(result, HttpResponse):
            return result
        return HttpResponse(200, {}, json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}).encode())


def transfer(src: str, dst: str, amount: int, token: str = USDFC_ADDRESS) -> dict[str, object]:
    return {"address": token, "topics": [TRANSFER_TOPIC, "0x" + word(src), "0x" + word(dst)],
            "data": "0x" + word(amount)}


class JsonRpcReaderTests(TestCase):
    def test_reads_encode_public_contract_calls(self) -> None:
        opener = FakeOpener("0x4cb2f", "0x" + word(7),
                            "0x" + word(9) + word(4) + word(1) + word(123))
        reader = JsonRpcCalibration(URL, opener)
        self.assertEqual(reader.chain_id(), 314159)
        self.assertEqual(reader.usdfc_balance(PAYER), 7)
        self.assertEqual(reader.pay_account(PAYER), PayAccount(9, 4, 1, 123))
        self.assertEqual(PayAccount(9, 4, 1, 123).available, 5)
        balance, accounts = (b["params"] for b in opener.bodies[1:])
        self.assertEqual(balance, [{"to": USDFC_ADDRESS, "data": BALANCE_OF + word(PAYER)}, "latest"])
        self.assertEqual(accounts, [{"to": FILECOIN_PAY_ADDRESS,
                                     "data": ACCOUNTS + word(USDFC_ADDRESS) + word(PAYER)}, "latest"])
        self.assertEqual({b["method"] for b in opener.bodies}, {"eth_chainId", "eth_call"})
        self.assertEqual(set(opener.urls), {URL})

    def test_deposit_from_payer_transfer_logs_only(self) -> None:
        receipt = {"status": "0x1", "logs": [
            transfer(PAYER, FILECOIN_PAY_ADDRESS, 5),
            transfer(PAYER, FILECOIN_PAY_ADDRESS, 2),
            transfer("0x" + "01" * 20, FILECOIN_PAY_ADDRESS, 100),   # another sender
            transfer(PAYER, "0x" + "02" * 20, 100),                  # not to Pay
            transfer(PAYER, FILECOIN_PAY_ADDRESS, 100, token="0x" + "03" * 20),  # not USDFC
        ]}
        reader = JsonRpcCalibration(URL, FakeOpener(receipt, None, dict(receipt, status="0x0")))
        self.assertEqual(reader.deposit_transfers("0x" + "aa" * 32, PAYER), 7)
        self.assertIsNone(reader.deposit_transfers("0x" + "aa" * 32, PAYER))
        self.assertEqual(reader.deposit_transfers("0x" + "aa" * 32, PAYER), 0)

    def test_failures_are_read_failed(self) -> None:
        cases: list[object] = [
            TransportError("TimeoutError: no HTTP reply"),
            HttpResponse(502, {}, b""),
            HttpResponse(200, {}, b"not json"),
            HttpResponse(200, {}, json.dumps({"error": {"code": -1}}).encode()),
        ]
        for case in cases:
            with self.subTest(case=case), self.assertRaises(ReadFailed):
                JsonRpcCalibration(URL, FakeOpener(case)).chain_id()
        with self.assertRaises(ReadFailed):
            JsonRpcCalibration(URL, FakeOpener("0x" + word(1))).pay_account(PAYER)

    def test_lazy_reader_builds_on_first_use_only(self) -> None:
        built: list[int] = []

        def factory() -> FakeCalibration:
            built.append(1)
            return FakeCalibration()

        lazy = LazyCalibration(factory)
        self.assertEqual(built, [])
        self.assertEqual(lazy.chain_id(), 314159)
        lazy.pay_account(PAYER)
        self.assertEqual(built, [1])


class ProductionWiringTests(PipelineCase):
    def filecoin_step(self) -> FilecoinStep:
        return next(s for s in self.engine.steps if isinstance(s, FilecoinStep))

    def test_injected_reads_reach_the_step(self) -> None:
        self.assertIs(self.filecoin_step().reads, self.calibration)

    def test_default_reader_is_lazy_on_configured_read_rpc(self) -> None:
        self.ports = replace(self.ports, calibration=None)
        built: list[str] = []
        fake = FakeCalibration()

        def factory(url: str) -> FakeCalibration:
            built.append(url)
            return fake

        with patch("modelhub_archiver.pipeline.build.JsonRpcCalibration", side_effect=factory):
            self.reopen()
            self.assertIsInstance(self.filecoin_step().reads, LazyCalibration)
            self.assertEqual(built, [])
            self.script()
            summary = self.engine.run(True, only=REPO)
        self.assertEqual(summary["done"], 1, summary)
        self.assertEqual(built, [self.config.chains.calibration.read_rpc_url])
        self.assertIn(("pay_account", SENDER), fake.calls)
        self.assertEqual(self.engine.store.get(REPO, A).usdfc_spent, 0)  # type: ignore[union-attr]

    def test_zero_budget_engine_run_stops_before_filecoin_send(self) -> None:
        self.config = replace(self.config, budgets=replace(self.config.budgets, usdfc_per_month=0))
        self.reopen()
        self.script()
        summary = self.engine.run(True, only=REPO)
        self.assertEqual(summary["stopped_by"], Budget.USDFC.value)
        self.assertFalse(any(a[:2] == ("filecoin", "upload") and "--send" in a for a in self.args()))
        self.assertEqual(self.engine.store.get(REPO, A).stage, Stage.TORRENT)  # type: ignore[union-attr]
        self.assertEqual(self.calibration.calls, [])
