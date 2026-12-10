from dataclasses import asdict, dataclass, fields, replace
from hashlib import sha256

from .merkle import merkle_root, verify_merkle_proof
from .transaction import (
    CoinbaseTransaction,
    Transaction,
    canonical_json,
    decode_json,
    transaction_from_dict,
    validate_hex,
)


MIN_DIFFICULTY = 1
INITIAL_DIFFICULTY = 3
MAX_DIFFICULTY = 6
MAX_NONCE = 2**64 - 1
MAX_BLOCK_SIZE = 16 * 1024
RETARGET_INTERVAL = 10
TARGET_BLOCK_TIME = 10
BlockTransaction = Transaction | CoinbaseTransaction


def _header_hash(data: dict[str, str | int]) -> str:
    return sha256(canonical_json(data)).hexdigest()


def _validate_transactions(transactions: object) -> None:
    if not isinstance(transactions, tuple) or not all(
        isinstance(transaction, BlockTransaction) for transaction in transactions
    ):
        raise ValueError("Block transactions must be transfers or coinbase transactions")


def _transaction_root(transactions: tuple[BlockTransaction, ...]) -> str:
    txids = [transaction.txid for transaction in transactions]
    # Merkle leaf duplication can otherwise give an appended duplicate the same root.
    if len(set(txids)) != len(txids):
        raise ValueError("Block contains duplicate transaction IDs")
    return merkle_root(txids)


@dataclass(frozen=True, slots=True)
class BlockHeader:
    index: int
    timestamp: int
    previous_hash: str
    merkle_root: str
    difficulty: int
    nonce: int

    def __post_init__(self) -> None:
        if type(self.index) is not int or self.index < 0:
            raise ValueError("Block index must be a non-negative integer")
        if type(self.timestamp) is not int or self.timestamp < 0:
            raise ValueError("Block timestamp must be a non-negative integer")
        if (
            type(self.difficulty) is not int
            or not MIN_DIFFICULTY <= self.difficulty <= MAX_DIFFICULTY
        ):
            raise ValueError(
                f"Block difficulty must be an integer from {MIN_DIFFICULTY} to {MAX_DIFFICULTY}"
            )
        if type(self.nonce) is not int or not 0 <= self.nonce <= MAX_NONCE:
            raise ValueError(f"Block nonce must be an integer from 0 to {MAX_NONCE}")
        validate_hex("previous_hash", self.previous_hash, 32)
        validate_hex("merkle_root", self.merkle_root, 32)

    def to_dict(self) -> dict[str, str | int]:
        return asdict(self)

    def to_json(self) -> bytes:
        return canonical_json(self.to_dict())

    @property
    def hash(self) -> str:
        return _header_hash(self.to_dict())

    @classmethod
    def from_dict(cls, data: object) -> "BlockHeader":
        if not isinstance(data, dict) or data.keys() != {field.name for field in fields(cls)}:
            raise ValueError("Block header must contain exactly the required fields")
        return cls(**data)


GENESIS_HEADER = BlockHeader(0, 0, "0" * 64, merkle_root(()), INITIAL_DIFFICULTY, 1908)


def retarget_difficulty(previous: BlockHeader, window_start: BlockHeader) -> int:
    index = previous.index + 1
    if index <= RETARGET_INTERVAL or (index - 1) % RETARGET_INTERVAL != 0:
        return previous.difficulty
    elapsed = previous.timestamp - window_start.timestamp
    target = (RETARGET_INTERVAL - 1) * TARGET_BLOCK_TIME
    if elapsed * 2 < target:
        return min(previous.difficulty + 1, MAX_DIFFICULTY)
    if elapsed > target * 2:
        return max(previous.difficulty - 1, MIN_DIFFICULTY)
    return previous.difficulty


def verify_header_link(header: BlockHeader, previous: BlockHeader, difficulty: int) -> None:
    if header.index != previous.index + 1:
        raise ValueError(f"Invalid block index: expected {previous.index + 1}")
    if header.previous_hash != previous.hash:
        raise ValueError("Block previous_hash does not match the previous block")
    if header.timestamp < previous.timestamp:
        raise ValueError("Block timestamp precedes the previous block")
    if header.difficulty != difficulty:
        raise ValueError(f"Invalid block difficulty: expected {difficulty}")


def _verify_pow(digest: str, difficulty: int) -> None:
    if not digest.startswith("0" * difficulty):
        raise ValueError("Block hash does not meet Proof of Work difficulty")


class LightClient:
    __slots__ = ("_headers",)

    def __init__(self, records: object) -> None:
        if not isinstance(records, list):
            raise ValueError("Expected a list of block headers")
        headers = tuple(BlockHeader.from_dict(record) for record in records)
        if not headers or headers[0] != GENESIS_HEADER:
            raise ValueError("Expected the genesis header")
        _verify_pow(headers[0].hash, headers[0].difficulty)
        for index, header in enumerate(headers[1:], start=1):
            previous = headers[index - 1]
            start = headers[max(0, index - RETARGET_INTERVAL)]
            verify_header_link(header, previous, retarget_difficulty(previous, start))
            _verify_pow(header.hash, header.difficulty)
        self._headers = headers

    @property
    def headers(self) -> tuple[BlockHeader, ...]:
        return self._headers

    def verify_inclusion(self, block_hash: str, txid: str, proof: object) -> bool:
        for header in self._headers:
            if header.hash == block_hash:
                return verify_merkle_proof(txid, proof, header.merkle_root)
        return False


@dataclass(frozen=True, slots=True)
class Block:
    header: BlockHeader
    transactions: tuple[BlockTransaction, ...]
    hash: str

    def __post_init__(self) -> None:
        if not isinstance(self.header, BlockHeader):
            raise ValueError("Block header must be a BlockHeader")
        _validate_transactions(self.transactions)
        validate_hex("Block hash", self.hash, 32)

    @classmethod
    def create(
        cls,
        index: int,
        timestamp: int,
        previous_hash: str,
        transactions: list[BlockTransaction] | tuple[BlockTransaction, ...],
        difficulty: int = INITIAL_DIFFICULTY,
    ) -> "Block":
        if not isinstance(transactions, (list, tuple)):
            raise ValueError("Block transactions must be a list or tuple")
        entries = tuple(transactions)
        _validate_transactions(entries)
        header = BlockHeader(
            index, timestamp, previous_hash, _transaction_root(entries), difficulty, 0
        )
        return cls(header, entries, header.hash)

    def mine(self) -> "Block":
        self.verify_size()
        self._verify_merkle_root()
        data = self.header.to_dict()
        prefix = "0" * self.header.difficulty
        for nonce in range(MAX_NONCE + 1):
            data["nonce"] = nonce
            digest = _header_hash(data)
            if digest.startswith(prefix):
                mined = replace(self, header=replace(self.header, nonce=nonce), hash=digest)
                mined.verify_size()
                return mined
        raise ValueError("No valid Proof of Work nonce found in the allowed range")

    def verify_pow(self) -> None:
        if self.hash != self.header.hash:
            raise ValueError("Block hash does not match the header")
        _verify_pow(self.hash, self.header.difficulty)

    @property
    def size(self) -> int:
        return len(self.to_json())

    def fits_mining_budget(self) -> bool:
        nonce_growth = len(str(MAX_NONCE)) - len(str(self.header.nonce))
        return self.size + nonce_growth <= MAX_BLOCK_SIZE

    def verify_size(self) -> None:
        if self.size > MAX_BLOCK_SIZE:
            raise ValueError(f"Block exceeds the {MAX_BLOCK_SIZE}-byte limit")

    def _verify_merkle_root(self) -> None:
        if self.header.merkle_root != _transaction_root(self.transactions):
            raise ValueError("Merkle root does not match the block transactions")

    def verify(self) -> None:
        self.verify_size()
        self.verify_pow()
        self._verify_merkle_root()

    def to_dict(self) -> dict[str, object]:
        return {
            "header": self.header.to_dict(),
            "transactions": [transaction.to_dict() for transaction in self.transactions],
            "hash": self.hash,
        }

    def to_json(self) -> bytes:
        return canonical_json(self.to_dict())

    @classmethod
    def from_dict(cls, data: object) -> "Block":
        """Restore the block structure. Call verify() to check its integrity and PoW."""
        if not isinstance(data, dict) or data.keys() != {"header", "transactions", "hash"}:
            raise ValueError("Block must contain exactly the required fields")
        if not isinstance(data["transactions"], list):
            raise ValueError("Block transactions must be a list")
        header = BlockHeader.from_dict(data["header"])
        transactions = tuple(transaction_from_dict(item) for item in data["transactions"])
        return cls(header, transactions, data["hash"])

    @classmethod
    def from_json(cls, data: bytes | str) -> "Block":
        return cls.from_dict(decode_json(data))
