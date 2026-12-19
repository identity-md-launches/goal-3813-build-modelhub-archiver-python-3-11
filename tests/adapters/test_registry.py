import sys
from dataclasses import replace
from datetime import UTC, datetime
from unittest import TestCase

from modelhub_archiver.adapters import SEPOLIA_CHAIN_ID, RegistryError, Web3RegistryChain
from modelhub_archiver.core.ports import Receipt

from .support import example_config

REPO_ID = "0x" + "ab" * 32
HEAD = "0x" + "cd" * 32
ZERO = "0x" + "00" * 32
TX = "0x" + "11" * 32
ADDRESS = "0x" + "22" * 20
SECRET_URL = "https://rpc.example/v2/secret-token"


class Missing(Exception):
    pass


class StubCall:
    def __init__(self, outcome: object) -> None:
        self.outcome = outcome

    def call(self) -> object:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class StubFunctions:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self.results: dict[str, object] = {
            "repoIdOf": bytes.fromhex(REPO_ID[2:]), "repoExists": True,
            "headOf": bytes.fromhex(HEAD[2:]),
        }

    def __getattr__(self, name: str):  # type: ignore[no-untyped-def]
        def function(argument: object) -> StubCall:
            self.calls.append((name, argument))
            return StubCall(self.results[name])
        return function


class StubContract:
    def __init__(self) -> None:
        self.functions = StubFunctions()


class StubEth:
    def __init__(self) -> None:
        self.chain_id = SEPOLIA_CHAIN_ID
        self.chain_reads = 0
        self.gas_price = 3_000_000_000
        self.blocks: dict[object, dict[str, object]] = {
            "latest": {"baseFeePerGas": 2_000_000_000, "timestamp": 1_800_000_000},
            7: {"timestamp": 1_767_225_600},
        }
        self.receipts: dict[str, object] = {}
        self.transactions: dict[str, dict[str, object]] = {}
        self.balances: dict[str, object] = {ADDRESS: 5 * 10**17}

    def get_block(self, number: object) -> dict[str, object]:
        return self.blocks[number]

    def get_balance(self, address: str) -> object:
        return self.balances[address]

    def get_transaction_receipt(self, tx: str) -> object:
        if tx not in self.receipts:
            raise Missing(f"not found at {SECRET_URL}")
        return self.receipts[tx]

    def get_transaction(self, tx: str) -> dict[str, object]:
        return self.transactions[tx]


class RegistryTests(TestCase):
    def setUp(self) -> None:
        self.sepolia = example_config().chains.sepolia
        self.contract = StubContract()
        self.eth = StubEth()
        self.chain = Web3RegistryChain(self.sepolia, contract=self.contract, eth=self.eth,
                                       not_found=(Missing,))

    def test_stubs_need_neither_web3_nor_the_cli(self) -> None:
        self.assertNotIn("web3", sys.modules)
        self.assertNotIn("modelhub_cli", sys.modules)
        self.assertIsNone(self.chain.address)

    def test_reads_repo_id_exists_and_head(self) -> None:
        self.assertEqual(self.chain.repo_id_of("archive/owner/name"), REPO_ID)
        self.assertTrue(self.chain.repo_exists(REPO_ID))
        self.assertEqual(self.chain.head_of(REPO_ID.upper().replace("0X", "0x")), HEAD)
        raw = bytes.fromhex(REPO_ID[2:])
        self.assertEqual(self.contract.functions.calls, [
            ("repoIdOf", "archive/owner/name"), ("repoExists", raw), ("headOf", raw)])
        self.contract.functions.results.update(repoExists=False, headOf=bytes(32))
        self.assertFalse(self.chain.repo_exists(REPO_ID))
        self.assertEqual(self.chain.head_of(REPO_ID), ZERO)
        self.contract.functions.results["headOf"] = HEAD.upper().replace("0X", "0x")
        self.assertEqual(self.chain.head_of(REPO_ID), HEAD)

    def test_rejects_malformed_values(self) -> None:
        for bad in ("ab" * 32, "0x1234", "0x" + "zz" * 32, ""):
            with self.assertRaises(RegistryError):
                self.chain.repo_exists(bad)
            with self.assertRaises(RegistryError):
                self.chain.head_of(bad)
            with self.assertRaises(RegistryError):
                self.chain.receipt(bad)
        self.assertEqual(self.contract.functions.calls, [])
        for result in (b"\x01" * 31, "0x12", None, 5):
            self.contract.functions.results["repoIdOf"] = result
            with self.assertRaises(RegistryError):
                self.chain.repo_id_of("archive/a/b")
        self.contract.functions.results["repoExists"] = 1
        with self.assertRaises(RegistryError):
            self.chain.repo_exists(REPO_ID)
        with self.assertRaises(RegistryError):
            self.chain.balance_wei("0x1234")

    def test_fee_estimate_and_balance(self) -> None:
        self.assertEqual(self.chain.estimate_fee_wei(100_000), 100_000 * 5_000_000_000)
        self.assertEqual(self.chain.estimate_fee_wei(0), 0)
        del self.eth.blocks["latest"]["baseFeePerGas"]
        self.assertEqual(self.chain.estimate_fee_wei(21_000), 21_000 * 3_000_000_000)
        self.assertEqual(self.chain.balance_wei(ADDRESS), 5 * 10**17)
        with self.assertRaises(ValueError):
            self.chain.estimate_fee_wei(-1)
        self.eth.gas_price = 1.5
        with self.assertRaises(RegistryError):
            self.chain.estimate_fee_wei(1)

    def test_receipt_pending_then_mined(self) -> None:
        self.assertIsNone(self.chain.receipt(TX))
        self.eth.receipts[TX] = {"blockNumber": None}
        self.assertIsNone(self.chain.receipt(TX))
        self.eth.receipts[TX] = None
        self.assertIsNone(self.chain.receipt(TX))
        self.eth.receipts[TX] = {"blockNumber": 7, "status": 1, "gasUsed": 90_000,
                                 "effectiveGasPrice": 4_000_000_000}
        self.assertEqual(self.chain.receipt(TX), Receipt(
            1, 90_000, 4_000_000_000, datetime(2026, 1, 1, tzinfo=UTC),
            chain_id=SEPOLIA_CHAIN_ID, block_number=7))
        self.eth.receipts[TX] = {"blockNumber": 7, "status": 0, "gasUsed": "0x10"}
        self.eth.transactions[TX] = {"gasPrice": 9}
        found = self.chain.receipt(TX)
        assert found is not None
        self.assertEqual((found.status, found.gas_used, found.effective_gas_price), (0, 16, 9))
        self.assertEqual(found.block_time.utcoffset().total_seconds(), 0)

    def test_receipt_reads_attribute_records(self) -> None:
        class Record:
            blockNumber = 7
            status = 1
            gasUsed = 5
            effectiveGasPrice = 6

        self.eth.receipts[TX] = Record()
        found = self.chain.receipt(TX)
        assert found is not None
        self.assertEqual(found.gas_used * found.effective_gas_price, 30)

    def test_wrong_chain_is_refused_and_checked_once(self) -> None:
        self.eth.chain_id = 1
        with self.assertRaisesRegex(RegistryError, "11155111"):
            self.chain.repo_id_of("archive/a/b")
        with self.assertRaises(RegistryError):
            self.chain.balance_wei(ADDRESS)
        self.assertEqual(self.contract.functions.calls, [])
        self.eth.chain_id = SEPOLIA_CHAIN_ID
        self.assertEqual(self.chain.repo_id_of("archive/a/b"), REPO_ID)
        self.eth.chain_id = 1
        self.assertEqual(self.chain.repo_id_of("archive/a/b"), REPO_ID)

    def test_rpc_errors_are_wrapped_without_their_text(self) -> None:
        self.contract.functions.results["headOf"] = ConnectionError(SECRET_URL)
        with self.assertRaises(RegistryError) as caught:
            self.chain.head_of(REPO_ID)
        self.assertNotIn("secret-token", str(caught.exception))
        self.assertIn("ConnectionError", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        strict = Web3RegistryChain(self.sepolia, contract=self.contract, eth=self.eth)
        with self.assertRaises(RegistryError) as caught:
            strict.receipt(TX)
        self.assertNotIn("secret-token", str(caught.exception))

    def test_real_constructor_refuses_a_placeholder_rpc_url(self) -> None:
        self.assertTrue(self.sepolia.read_rpc_url.startswith("REPLACE-"))
        for kwargs in ({}, {"contract": self.contract}, {"eth": self.eth}):
            with self.assertRaisesRegex(RegistryError, "read_rpc_url"):
                Web3RegistryChain(self.sepolia, **kwargs)

    def test_real_constructor_reports_missing_packages(self) -> None:
        blocked = {name: sys.modules.get(name) for name in ("web3", "modelhub_cli")}
        for name in blocked:
            sys.modules[name] = None  # type: ignore[assignment]  # makes the import fail
        try:
            sepolia = replace(self.sepolia, read_rpc_url=SECRET_URL)
            with self.assertRaises(RegistryError) as caught:
                Web3RegistryChain(sepolia)
            self.assertNotIn("secret-token", str(caught.exception))
        finally:
            for name, module in blocked.items():
                if module is None:
                    del sys.modules[name]
                else:
                    sys.modules[name] = module
