import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass, fields
from hashlib import sha256

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .wallet import address_from_public_key, public_key_bytes, sign_bytes, verify_signature


TRANSFER_TYPE = "transfer"
COINBASE_TYPE = "coinbase"
BLOCK_REWARD = 50


def canonical_json(data: object) -> bytes:
    return json.dumps(
        data, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("utf-8")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("JSON object contains duplicate fields")
    return data


def decode_json(data: bytes | str) -> object:
    if isinstance(data, bytes):
        data = data.decode("utf-8")
    try:
        return json.loads(data, object_pairs_hook=_unique_object)
    except RecursionError as error:
        raise ValueError("JSON nesting exceeds the parser limit") from error


def validate_hex(field: str, value: object, size: int) -> None:
    if (
        not isinstance(value, str)
        or len(value) != 2 * size
        or any(char not in "0123456789abcdef" for char in value)
    ):
        raise ValueError(f"{field} must be {size} bytes in lowercase hexadecimal")


def _signing_bytes(data: dict[str, str | int]) -> bytes:
    return canonical_json({key: value for key, value in data.items() if key != "signature"})


def _transaction_id(data: dict[str, str | int]) -> str:
    return sha256(canonical_json(data)).hexdigest()


@dataclass(frozen=True, slots=True)
class Transaction:
    sender: str
    recipient: str
    amount: int
    fee: int
    nonce: int
    public_key: str
    signature: str

    def __post_init__(self) -> None:
        validate_hex("sender", self.sender, 32)
        validate_hex("recipient", self.recipient, 32)
        validate_hex("public_key", self.public_key, 32)
        validate_hex("signature", self.signature, 64)

        if type(self.amount) is not int or self.amount <= 0:
            raise ValueError("amount must be a positive integer")
        if type(self.fee) is not int or self.fee < 0:
            raise ValueError("fee must be a non-negative integer")
        if type(self.nonce) is not int or self.nonce < 0:
            raise ValueError("nonce must be a non-negative integer")

    @classmethod
    def sign(
        cls, private_key: Ed25519PrivateKey, recipient: str, amount: int, fee: int, nonce: int
    ) -> "Transaction":
        public_key = public_key_bytes(private_key)
        data: dict[str, str | int] = {
            "type": TRANSFER_TYPE,
            "sender": address_from_public_key(public_key),
            "recipient": recipient,
            "amount": amount,
            "fee": fee,
            "nonce": nonce,
            "public_key": public_key.hex(),
        }
        data["signature"] = sign_bytes(private_key, _signing_bytes(data)).hex()
        return cls.from_dict(data)

    def verify(self) -> None:
        public_key = bytes.fromhex(self.public_key)
        if address_from_public_key(public_key) != self.sender:
            raise ValueError("Public key does not match sender address")
        if not verify_signature(public_key, self.signing_bytes(), bytes.fromhex(self.signature)):
            raise ValueError("Invalid transaction signature")

    def signing_bytes(self) -> bytes:
        return _signing_bytes(self.to_dict())

    @property
    def txid(self) -> str:
        return _transaction_id(self.to_dict())

    def to_dict(self) -> dict[str, str | int]:
        return {"type": TRANSFER_TYPE, **asdict(self)}

    def to_json(self) -> bytes:
        return canonical_json(self.to_dict())

    @classmethod
    def from_dict(cls, data: object) -> "Transaction":
        names = {field.name for field in fields(cls)}
        if not isinstance(data, dict) or data.keys() != names | {"type"}:
            raise ValueError("Transfer must contain exactly the required fields")
        if data["type"] != TRANSFER_TYPE:
            raise ValueError("Transaction type must be transfer")
        return cls(**{name: data[name] for name in names})

    @classmethod
    def from_json(cls, data: bytes | str) -> "Transaction":
        return cls.from_dict(decode_json(data))


@dataclass(frozen=True, slots=True)
class CoinbaseTransaction:
    recipient: str
    amount: int
    height: int

    def __post_init__(self) -> None:
        validate_hex("recipient", self.recipient, 32)
        if type(self.amount) is not int or self.amount <= 0:
            raise ValueError("Coinbase amount must be a positive integer")
        if type(self.height) is not int or self.height < 0:
            raise ValueError("Coinbase height must be a non-negative integer")

    @classmethod
    def for_block(
        cls, recipient: str, height: int, transfers: Iterable[Transaction]
    ) -> "CoinbaseTransaction":
        amount = BLOCK_REWARD
        for transfer in transfers:
            if not isinstance(transfer, Transaction):
                raise ValueError("Coinbase fees must come from transfers")
            amount += transfer.fee
        return cls(recipient, amount, height)

    @property
    def txid(self) -> str:
        return _transaction_id(self.to_dict())

    def to_dict(self) -> dict[str, str | int]:
        return {"type": COINBASE_TYPE, **asdict(self)}


def transaction_from_dict(data: object) -> Transaction | CoinbaseTransaction:
    if isinstance(data, dict) and data.get("type") == COINBASE_TYPE:
        if data.keys() != {"type", "recipient", "amount", "height"}:
            raise ValueError("Coinbase must contain exactly the required fields")
        return CoinbaseTransaction(data["recipient"], data["amount"], data["height"])
    return Transaction.from_dict(data)
