"""Web3RegistryChain turns a receipt's registry logs into RegistryEvent evidence.

The contract and eth stubs stand in for web3 (no package, no network): the stub's
``events.NAME().process_receipt`` plays web3's pinned-ABI log decoder.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest import TestCase

from modelhub_archiver.adapters import SEPOLIA_CHAIN_ID, Web3RegistryChain
from modelhub_archiver.core.ports import RegistryEvent
from tests.adapters.support import example_config

REGISTRY = "0x" + "Ab" * 20
OTHER = "0x" + "99" * 20
SENDER = "0x" + "7A" * 20
REPO_ID = bytes.fromhex("11" * 32)
COMMIT = bytes.fromhex("22" * 32)
ZERO = bytes(32)
TX = "0x" + "44" * 32


class StubEvent:
    def __init__(self, logs: list[dict[str, object]], seen: list[dict[str, object]]) -> None:
        self.logs = logs
        self.seen = seen

    def process_receipt(self, receipt: object, **kwargs: object) -> list[dict[str, object]]:
        self.seen.append(dict(kwargs))
        return self.logs


class StubEvents:
    def __init__(self) -> None:
        self.logs: dict[str, list[dict[str, object]]] = {"RepoCreated": [], "CommitPushed": []}
        self.kwargs: list[dict[str, object]] = []

    def __getattr__(self, name: str):  # type: ignore[no-untyped-def]
        return lambda: StubEvent(self.logs[name], self.kwargs)


class StubContract:
    def __init__(self) -> None:
        self.address = REGISTRY
        self.events = StubEvents()
        self.functions = None


class StubEth:
    chain_id = SEPOLIA_CHAIN_ID

    def __init__(self) -> None:
        self.receipt: dict[str, object] = {
            "blockNumber": 9, "status": 1, "gasUsed": 100, "effectiveGasPrice": 7,
            "from": SENDER, "to": REGISTRY,
        }

    def get_transaction_receipt(self, tx: str) -> dict[str, object]:
        return self.receipt

    def get_block(self, number: object) -> dict[str, object]:
        return {"timestamp": 1_767_225_600}


class AdapterEventTests(TestCase):
    def setUp(self) -> None:
        self.contract = StubContract()
        self.eth = StubEth()
        self.chain = Web3RegistryChain(example_config().chains.sepolia, contract=self.contract,
                                       eth=self.eth, log_errors="discard")

    def test_registry_logs_become_evidence_and_foreign_logs_are_dropped(self) -> None:
        self.contract.events.logs["RepoCreated"] = [
            {"event": "RepoCreated", "address": REGISTRY, "logIndex": 1, "args": {
                "repoId": REPO_ID, "owner": SENDER, "baseRepoId": ZERO, "relation": 0,
                "slug": "archive/o/n"}},
            {"event": "RepoCreated", "address": OTHER, "logIndex": 0, "args": {
                "repoId": REPO_ID, "owner": SENDER, "baseRepoId": ZERO, "relation": 0,
                "slug": "archive/o/n"}},
        ]
        self.contract.events.logs["CommitPushed"] = [
            {"event": "CommitPushed", "address": REGISTRY, "logIndex": 2, "args": {
                "repoId": REPO_ID, "commitHash": COMMIT, "parentHash": ZERO, "author": SENDER,
                "index": 0, "timestamp": 5, "manifestCID": "bafkreix", "changelogURI": ""}},
        ]
        found = self.chain.receipt(TX)
        assert found is not None
        self.assertEqual((found.chain_id, found.sender, found.to, found.registry, found.block_number),
                         (SEPOLIA_CHAIN_ID, SENDER.lower(), REGISTRY.lower(), REGISTRY.lower(), 9))
        self.assertEqual(found.block_time, datetime(2026, 1, 1, tzinfo=UTC))
        self.assertEqual([e.name for e in found.events], ["RepoCreated", "CommitPushed"])
        created: RegistryEvent = found.events[0]
        self.assertEqual(created.address, REGISTRY.lower())
        self.assertEqual(dict(created.args), {
            "repoId": "0x" + "11" * 32, "owner": SENDER.lower(), "baseRepoId": "0x" + "00" * 32,
            "relation": 0, "slug": "archive/o/n"})
        self.assertEqual(found.events[1].args["commitHash"], "0x" + "22" * 32)
        self.assertEqual(self.contract.events.kwargs, [{"errors": "discard"}] * 2)

    def test_receipt_without_registry_logs_has_no_evidence(self) -> None:
        self.eth.receipt["to"] = None
        found = self.chain.receipt(TX)
        assert found is not None
        self.assertEqual((found.events, found.to), ((), None))

    def test_stub_without_events_or_address_yields_no_evidence(self) -> None:
        class Bare:
            functions = None

        chain = Web3RegistryChain(example_config().chains.sepolia, contract=Bare(), eth=self.eth)
        found = chain.receipt(TX)
        assert found is not None
        self.assertEqual((found.events, found.registry), ((), None))
