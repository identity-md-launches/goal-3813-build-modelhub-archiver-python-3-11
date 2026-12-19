"""Read-only view of the ModelRegistry on Sepolia. Signs and sends nothing."""

import importlib
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, TypeVar

from ..core.config import Sepolia
from ..core.errors import ArchiverError
from ..core.ports import Receipt, RegistryChain, RegistryEvent

SEPOLIA_CHAIN_ID = 11155111
_ABI_NAME = "ModelRegistry"
_BYTES32 = re.compile(r"0x[0-9a-fA-F]{64}")
_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
_PLACEHOLDER = "REPLACE-"
#: The ModelRegistry events a registry write is verified against (pinned ABI names).
EVENT_NAMES: tuple[str, ...] = ("RepoCreated", "CommitPushed")
T = TypeVar("T")


class RegistryError(ArchiverError):
    """A registry read failed. The message never carries the RPC's own text or URL."""


class Web3RegistryChain(RegistryChain):
    """repoIdOf, repoExists, headOf, fees, balances and receipts over the read RPC URL.

    Without `contract` and `eth`, the constructor imports web3, loads the ModelRegistry
    ABI through the installed modelhub_cli (hash-checked package data in
    modelhub_cli/abis) and takes the address from sepolia.registry_address, or from the
    CLI's own default while that is still a REPLACE- placeholder. It opens no connection;
    the first read checks the chain id. Tests pass both stubs and need neither package:
    `contract` is a web3 contract (functions.NAME(args).call()), `eth` is web3's eth
    module, `not_found` the exceptions that mean "transaction unknown".
    """

    def __init__(
        self,
        sepolia: Sepolia,
        *,
        contract: Any = None,
        eth: Any = None,
        not_found: tuple[type[BaseException], ...] = (),
        log_errors: object = None,
        timeout_seconds: float = 30.0,
        chain_id: int = SEPOLIA_CHAIN_ID,
    ) -> None:
        self._chain_id = chain_id
        self._chain_checked = False
        self._not_found = not_found
        self._checksum: Callable[[str], str] = _same
        self.address: str | None = None
        self._log_errors = log_errors
        if contract is None or eth is None:
            url = sepolia.read_rpc_url
            if url.startswith(_PLACEHOLDER):
                raise RegistryError("chains.sepolia.read_rpc_url is still a placeholder")
            try:
                web3 = importlib.import_module("web3")
                exceptions = importlib.import_module("web3.exceptions")
                self._log_errors = importlib.import_module("web3.logs").DISCARD
                abi = importlib.import_module("modelhub_cli.abi").load_abi(_ABI_NAME)
                address = sepolia.registry_address
                if address.startswith(_PLACEHOLDER):
                    defaults = importlib.import_module("modelhub_cli.chain").DEFAULT_ADDRESSES
                    address = defaults[_ABI_NAME]
            except ImportError as exc:
                raise RegistryError(
                    f"registry reads need web3 and modelhub-cli installed: {exc.name}"
                ) from None
            except (ValueError, KeyError, AttributeError) as exc:
                raise RegistryError(
                    f"modelhub-cli's pinned {_ABI_NAME} ABI or address is unusable: "
                    f"{type(exc).__name__}"
                ) from None
            if not isinstance(address, str) or not _ADDRESS.fullmatch(address):
                raise RegistryError("registry address is not an EVM address")
            client = web3.Web3(web3.Web3.HTTPProvider(
                url, request_kwargs={"timeout": timeout_seconds}))
            to_checksum = web3.Web3.to_checksum_address
            self._checksum = lambda value: str(to_checksum(value))
            self.address = self._checksum(address)
            if eth is None:
                eth = client.eth
            if contract is None:
                contract = client.eth.contract(address=self.address, abi=abi)
            self._not_found = (*not_found, exceptions.TransactionNotFound)
        self._contract = contract
        self._eth = eth
        if self.address is None:
            stub_address = getattr(contract, "address", None)
            if isinstance(stub_address, str) and _ADDRESS.fullmatch(stub_address):
                self.address = stub_address

    # -- port -----------------------------------------------------------------

    def repo_id_of(self, slug: str) -> str:
        return _hex32(self._read("repoIdOf", lambda: self._contract.functions.repoIdOf(slug).call()))

    def repo_exists(self, repo_id: str) -> bool:
        key = _bytes32(repo_id)
        found = self._read("repoExists", lambda: self._contract.functions.repoExists(key).call())
        if not isinstance(found, bool):
            raise RegistryError("repoExists: unexpected reply")
        return found

    def head_of(self, repo_id: str) -> str:
        """The head commit hash; 0x00…00 (64 zeros) for a repo without commits."""
        key = _bytes32(repo_id)
        return _hex32(self._read("headOf", lambda: self._contract.functions.headOf(key).call()))

    def estimate_fee_wei(self, gas_limit: int) -> int:
        """Upper estimate in wei for gas_limit gas: (gas price + latest base fee) per gas."""
        if gas_limit < 0:
            raise ValueError("gas_limit must not be negative")

        def per_gas() -> int:
            price = _uint(self._eth.gas_price)
            base = _field(self._eth.get_block("latest"), "baseFeePerGas")
            return price + (_uint(base) if base is not None else 0)

        return gas_limit * self._read("fee estimate", per_gas)

    def balance_wei(self, address: str) -> int:
        if not _ADDRESS.fullmatch(address):
            raise RegistryError("balance: not an EVM address")
        return self._read("balance", lambda: _uint(self._eth.get_balance(self._checksum(address))))

    def receipt(self, tx: str) -> Receipt | None:
        """None while the transaction is unknown or not yet in a block."""
        if not _BYTES32.fullmatch(tx):
            raise RegistryError("receipt: not a transaction hash")

        def read() -> Receipt | None:
            try:
                found = self._eth.get_transaction_receipt(tx)
            except self._not_found:
                return None
            if found is None or _field(found, "blockNumber") is None:
                return None
            price = _field(found, "effectiveGasPrice")
            if price is None:
                price = _field(self._eth.get_transaction(tx), "gasPrice")
            number = _field(found, "blockNumber")
            block = self._eth.get_block(number)
            return Receipt(
                status=_uint(_field(found, "status")),
                gas_used=_uint(_field(found, "gasUsed")),
                effective_gas_price=_uint(price),
                block_time=datetime.fromtimestamp(_uint(_field(block, "timestamp")), UTC),
                chain_id=self._chain_id,
                sender=_address_or_none(_field(found, "from")),
                to=_address_or_none(_field(found, "to")),
                registry=None if self.address is None else self.address.lower(),
                events=self._events(found),
                block_number=_uint(number),
            )

        return self._read("receipt", read)

    # -- internals ------------------------------------------------------------

    def _events(self, found: Any) -> tuple[RegistryEvent, ...]:
        """RepoCreated and CommitPushed logs emitted by this registry, decoded with the
        pinned ABI. Logs of other contracts or that do not decode are left out."""
        events = getattr(self._contract, "events", None)
        if events is None or self.address is None:
            return ()
        registry = self.address.lower()
        decoded: list[RegistryEvent] = []
        for name in EVENT_NAMES:
            kwargs: dict[str, object] = {}
            if self._log_errors is not None:
                kwargs["errors"] = self._log_errors
            for item in getattr(events, name)().process_receipt(found, **kwargs):
                emitter = _address_or_none(_field(item, "address"))
                if emitter != registry:
                    continue
                args = _field(item, "args")
                items = args.items() if hasattr(args, "items") else ()
                index = _field(item, "logIndex")
                decoded.append(RegistryEvent(
                    name=name, address=emitter,
                    args={str(k): _plain(v) for k, v in items},
                    log_index=_uint(index) if index is not None else 0,
                ))
        return tuple(sorted(decoded, key=lambda e: e.log_index))

    def _read(self, what: str, action: Callable[[], T]) -> T:
        try:
            if not self._chain_checked:
                found = self._eth.chain_id
                if found != self._chain_id:
                    raise RegistryError(
                        f"read RPC serves chain {found!r}, expected {self._chain_id}")
                self._chain_checked = True
            return action()
        except ArchiverError:
            raise
        except Exception as exc:
            # RPC errors can quote the URL, which may embed an access token.
            raise RegistryError(f"{what}: {type(exc).__name__} from the read RPC") from None


def _field(record: Any, name: str) -> Any:
    getter = getattr(record, "get", None)
    return getter(name) if callable(getter) else getattr(record, name, None)


def _uint(value: Any) -> int:
    if isinstance(value, str):
        value = int(value, 0)
    if type(value) is not int or value < 0:
        raise RegistryError("the read RPC returned a non-integer quantity")
    return value


def _bytes32(value: str) -> bytes:
    if not _BYTES32.fullmatch(value):
        raise RegistryError("expected a 0x-prefixed 32-byte hex value")
    return bytes.fromhex(value[2:])


def _hex32(value: Any) -> str:
    if isinstance(value, str) and _BYTES32.fullmatch(value):
        return value.lower()
    if isinstance(value, (bytes, bytearray)) and len(value) == 32:
        return "0x" + bytes(value).hex()
    raise RegistryError("the registry returned a value that is not bytes32")


def _address_or_none(value: Any) -> str | None:
    return value.lower() if isinstance(value, str) and _ADDRESS.fullmatch(value) else None


def _plain(value: Any) -> object:
    """bytes -> lowercase 0x hex, addresses lowercased, ints and strings kept."""
    if isinstance(value, (bytes, bytearray)):
        return "0x" + bytes(value).hex()
    if isinstance(value, str) and value.startswith(("0x", "0X")):
        return value.lower()
    if isinstance(value, bool) or isinstance(value, (int, str)):
        return value
    return repr(value)


def _same(address: str) -> str:
    return address
