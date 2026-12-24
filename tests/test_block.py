from dataclasses import replace
from hashlib import sha256
import json

import pytest

from block_cases import EMPTY_ROOT
from blockchain.block import Block, BlockHeader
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


def test_block_rejects_hash_below_the_required_work(empty_header):
    block = Block(empty_header, (), empty_header.hash)
    with pytest.raises(ValueError, match="Proof of Work difficulty"):
        block.verify_pow()


def test_block_proof_of_work_recalculates_the_stored_hash(empty_header):
    block = Block(empty_header, (), "00" * 32)
    with pytest.raises(ValueError, match="hash does not match the header"):
        block.verify_pow()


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
