from dataclasses import replace
from hashlib import sha256
import json

import pytest

from block_cases import EMPTY_ROOT, _candidate, _coinbase
from blockchain.block import MAX_BLOCK_SIZE, Block, BlockHeader
from blockchain.chain import Blockchain
from blockchain.transaction import CoinbaseTransaction, Transaction


@pytest.fixture
def empty_header():
    return BlockHeader(7, 1700000000, "ab" * 32, EMPTY_ROOT, 1, 0)


def test_block_header_has_canonical_json_and_sha256(empty_header):
    reordered = BlockHeader.from_dict(dict(reversed(list(empty_header.to_dict().items()))))
    expected = (
        b'{"difficulty":1,"index":7,"merkle_root":'
        b'"e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",'
        b'"nonce":0,"previous_hash":"' + b"ab" * 32 + b'","timestamp":1700000000}'
    )
    assert empty_header.to_json() == reordered.to_json() == expected
    assert empty_header.hash == "f99bb981814de4b2f841b9eb237ac1d2e750d0558380c41b2be351167c3f8245"


@pytest.fixture
def mined_block(transfer):
    coinbase = CoinbaseTransaction.for_block("cd" * 32, 7, [transfer])
    return Block.create(7, 1700000000, "ab" * 32, [coinbase, transfer], difficulty=1).mine()


def test_block_round_trips_through_json(mined_block):
    restored = Block.from_json(mined_block.to_json())
    assert restored == mined_block
    assert restored.to_json() == mined_block.to_json()
    assert isinstance(restored.transactions[0], CoinbaseTransaction)
    assert isinstance(restored.transactions[1], Transaction)
    restored.verify()


def test_block_mines_the_first_proof_of_work_nonce(empty_header):
    candidate = Block.create(7, 1700000000, "ab" * 32, [], difficulty=1)
    assert candidate.header == empty_header
    mined = candidate.mine()
    assert candidate.header.nonce == 0
    assert mined.header.nonce > 0
    assert mined.hash.startswith("0")
    assert mined.hash == sha256(mined.header.to_json()).hexdigest()
    for nonce in range(mined.header.nonce):
        previous = replace(mined.header, nonce=nonce)
        assert not sha256(previous.to_json()).hexdigest().startswith("0")
    mined.verify()


def test_block_defaults_to_difficulty_three():
    assert Block.create(7, 1700000000, "ab" * 32, []).header.difficulty == 3


def test_block_rejects_hash_below_the_required_work(empty_header):
    block = Block(empty_header, (), empty_header.hash)
    with pytest.raises(ValueError, match="Proof of Work difficulty"):
        block.verify_pow()


def test_block_proof_of_work_recalculates_the_stored_hash(empty_header):
    block = Block(empty_header, (), "00" * 32)
    with pytest.raises(ValueError, match="hash does not match the header"):
        block.verify_pow()


def test_block_detects_header_changes_after_mining(mined_block):
    changed = replace(mined_block.header, timestamp=mined_block.header.timestamp + 1)
    with pytest.raises(ValueError, match="hash does not match the header"):
        replace(mined_block, header=changed).verify()


def test_block_detects_transaction_changes_under_the_same_header(mined_block):
    coinbase, transfer = mined_block.transactions
    modified = replace(mined_block, transactions=(coinbase, replace(transfer, amount=31)))
    modified.verify_pow()
    with pytest.raises(ValueError, match="Merkle root does not match"):
        modified.verify()


def test_block_rejects_duplicate_transactions(mined_block):
    duplicate = replace(
        mined_block, transactions=(*mined_block.transactions, mined_block.transactions[-1])
    )
    with pytest.raises(ValueError, match="duplicate transaction IDs"):
        duplicate.verify()


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    [
        ("index", -1),
        ("index", True),
        ("timestamp", -1),
        ("timestamp", 1.0),
        ("previous_hash", "ab"),
        ("merkle_root", "GH" * 32),
        ("difficulty", 0),
        ("difficulty", 7),
        ("difficulty", True),
        ("nonce", -1),
        ("nonce", 2**64),
        ("nonce", False),
    ],
)
def test_block_rejects_invalid_header_fields(mined_block, field, invalid_value):
    payload = mined_block.to_dict()
    payload["header"][field] = invalid_value
    with pytest.raises(ValueError, match=field):
        Block.from_dict(payload)


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"header": []}, "Block header"),
        ({"transactions": {}}, "transactions must be a list"),
        ({"transactions": [None]}, "Transfer must contain"),
        ({"hash": "ab"}, "Block hash"),
        ({"extra": 0}, "required fields"),
    ],
)
def test_block_rejects_invalid_data(mined_block, changes, reason):
    with pytest.raises(ValueError, match=reason):
        Block.from_dict({**mined_block.to_dict(), **changes})


def test_block_json_rejects_duplicate_header_fields(mined_block):
    payload = mined_block.to_json().replace(b'"header":{', b'"header":{"index":7,', 1)
    with pytest.raises(ValueError, match="duplicate fields"):
        Block.from_json(payload)


def test_coinbase_includes_the_base_reward_and_transfer_fees(transfer, private_key):
    other = Transaction.sign(private_key, transfer.recipient, amount=1, fee=11, nonce=1)
    reward = CoinbaseTransaction.for_block(transfer.recipient, 7, [transfer, other])
    assert reward.to_dict() == {
        "type": "coinbase",
        "recipient": transfer.recipient,
        "amount": 63,
        "height": 7,
    }
    encoded = json.dumps(reward.to_dict(), sort_keys=True, separators=(",", ":")).encode()
    assert reward.txid == sha256(encoded).hexdigest()


def test_block_limit_measures_the_final_nonce(transfer, private_key):
    chain = Blockchain()
    transfers = [Transaction.sign(private_key, transfer.recipient, 1, 0, n) for n in range(33)]
    entries = [_coinbase(chain, *transfers), *transfers]
    base = _candidate(chain, entries)
    timestamp = 10 ** (MAX_BLOCK_SIZE - base.size + 1)
    block = _candidate(chain, entries, timestamp=timestamp)
    while any(replace(block.header, nonce=n).hash.startswith("000") for n in range(10)):
        timestamp += 1
        block = _candidate(chain, entries, timestamp=timestamp)
    assert block.size == MAX_BLOCK_SIZE
    block.verify_size()
    assert not block.fits_mining_budget()
    with pytest.raises(ValueError, match="16384-byte limit"):
        block.mine()
