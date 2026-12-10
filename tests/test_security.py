from dataclasses import replace
import json

import pytest

from block_cases import MINER_ADDRESS, _candidate, _coinbase
from blockchain.chain import Blockchain
from blockchain.transaction import Transaction


def test_chain_rejects_double_spend_without_partial_state_changes(funded_chain, transfer, private_key):
    first = Transaction.sign(private_key, transfer.recipient, amount=50, fee=0, nonce=0)
    second = Transaction.sign(private_key, transfer.recipient, amount=50, fee=0, nonce=1)
    funded_chain.add_transaction(first)
    with pytest.raises(ValueError, match="Insufficient available balance"):
        funded_chain.add_transaction(second)

    coinbase = _coinbase(funded_chain, first, second)
    previous_blocks = funded_chain.blocks
    previous_ids = funded_chain.confirmed_txids
    block = _candidate(funded_chain, [coinbase, first, second]).mine()
    with pytest.raises(ValueError, match="Insufficient confirmed balance"):
        funded_chain.add_block(block)
    assert funded_chain.blocks == previous_blocks
    assert funded_chain.confirmed_txids == previous_ids
    assert funded_chain.balance(transfer.sender) == 50
    assert funded_chain.balance(transfer.recipient) == funded_chain.balance(MINER_ADDRESS) == 0
    assert funded_chain.next_nonce(transfer.sender) == 0
    assert funded_chain.pending_transactions == (first,)


def test_chain_rejects_confirmed_transfer_replay(funded_chain, transfer):
    funded_chain.add_transaction(transfer)
    funded_chain.mine(MINER_ADDRESS, timestamp=110)
    with pytest.raises(ValueError, match="Stale nonce"):
        funded_chain.add_transaction(transfer)
    replay = _candidate(funded_chain, [_coinbase(funded_chain, transfer), transfer]).mine()
    with pytest.raises(ValueError, match="Invalid transfer nonce"):
        funded_chain.add_block(replay)


def test_chain_rejects_transfer_with_invalid_signature_inside_mined_block(funded_chain, transfer):
    invalid = replace(transfer, signature="00" * 64)
    block = _candidate(funded_chain, [_coinbase(funded_chain, invalid), invalid]).mine()
    block.verify()
    with pytest.raises(ValueError, match="Invalid transaction signature"):
        funded_chain.add_block(block)


def test_chain_detects_old_transaction_changes_on_load(tmp_path, funded_chain, transfer):
    funded_chain.add_transaction(transfer)
    funded_chain.mine(MINER_ADDRESS, timestamp=110)
    funded_chain.mine(MINER_ADDRESS, timestamp=120)
    path = tmp_path / "chain.json"
    funded_chain.save(path)
    records = json.loads(path.read_bytes())
    records[2]["transactions"][1]["amount"] += 1
    tampered = json.dumps(records).encode()
    path.write_bytes(tampered)
    with pytest.raises(ValueError, match="Block 2: Merkle root does not match"):
        Blockchain(path)
    assert path.read_bytes() == tampered


def test_chain_detects_broken_link_after_an_old_block_is_remined(tmp_path, funded_chain):
    funded_chain.mine(MINER_ADDRESS, timestamp=110)
    records = [block.to_dict() for block in funded_chain.blocks]
    old = funded_chain.blocks[1]
    modified = replace(old, header=replace(old.header, timestamp=101)).mine()
    modified.verify()
    assert modified.hash != old.hash
    records[1] = modified.to_dict()
    path = tmp_path / "chain.json"
    path.write_text(json.dumps(records), encoding="utf-8")
    with pytest.raises(ValueError, match="Block 2: Block previous_hash"):
        Blockchain(path)
