from collections.abc import Iterable, Iterator
from hashlib import sha256

from .transaction import validate_hex


def _leaf(txid: str) -> bytes:
    validate_hex("Transaction ID", txid, 32)
    return sha256(b"\x00" + bytes.fromhex(txid)).digest()


def _parent(left: bytes, right: bytes) -> bytes:
    return sha256(b"\x01" + left + right).digest()


def _levels(txids: Iterable[str]) -> Iterator[list[bytes]]:
    level = [_leaf(txid) for txid in txids]
    while level:
        yield level
        if len(level) == 1:
            return
        level = [
            _parent(level[index], level[min(index + 1, len(level) - 1)])
            for index in range(0, len(level), 2)
        ]


def merkle_root(txids: Iterable[str]) -> str:
    root = sha256(b"").digest()
    for level in _levels(txids):
        root = level[0]
    return root.hex()


def merkle_proof(txids: Iterable[str], target: int | str) -> dict:
    txids = tuple(txids)
    if isinstance(target, str):
        try:
            target = txids.index(target)
        except ValueError as error:
            raise ValueError("Unknown transaction") from error
    if type(target) is not int or not 0 <= target < len(txids):
        raise ValueError("Unknown transaction position")

    position = target
    path = []
    for level in _levels(txids):
        if len(level) == 1:
            break
        sibling = min(position ^ 1, len(level) - 1)
        path.append({"side": "left" if position % 2 else "right", "hash": level[sibling].hex()})
        position //= 2
    return {"index": target, "leaf_count": len(txids), "path": path}


def root_from_proof(txid: str, proof: object) -> str:
    current = _leaf(txid)
    if not isinstance(proof, dict) or proof.keys() != {"index", "leaf_count", "path"}:
        raise ValueError("Invalid proof fields")
    index, count, path = proof["index"], proof["leaf_count"], proof["path"]
    if type(index) is not int or type(count) is not int or not 0 <= index < count:
        raise ValueError("Invalid proof position or leaf count")
    if not isinstance(path, list) or len(path) != (count - 1).bit_length():
        raise ValueError("Invalid proof path length")

    for step in path:
        side = "left" if index % 2 else "right"
        if not isinstance(step, dict) or step.keys() != {"side", "hash"} or step["side"] != side:
            raise ValueError("Invalid proof sibling direction")
        validate_hex("Sibling hash", step["hash"], 32)
        sibling = bytes.fromhex(step["hash"])
        if index % 2 == 0 and index + 1 == count and sibling != current:
            raise ValueError("Invalid duplicate sibling")
        current = _parent(sibling, current) if side == "left" else _parent(current, sibling)
        index //= 2
        count = (count + 1) // 2
    return current.hex()


def verify_merkle_proof(txid: str, proof: object, expected_root: str) -> bool:
    try:
        return root_from_proof(txid, proof) == expected_root
    except ValueError:
        return False
