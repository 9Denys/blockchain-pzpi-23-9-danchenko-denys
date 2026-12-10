from dataclasses import replace
from pathlib import Path
import json

import pytest

from block_cases import EMPTY_ROOT, MINER_ADDRESS, _candidate, _coinbase
from blockchain.block import MAX_BLOCK_SIZE, MAX_NONCE, Block, BlockHeader
from blockchain.chain import Blockchain, next_difficulty
from blockchain.transaction import CoinbaseTransaction, Transaction
from blockchain.wallet import address_from_public_key, generate_key_pair, public_key_bytes


def test_independent_chains_have_the_same_valid_genesis():
    first, second = Blockchain(), Blockchain()
    genesis = first.blocks[0]
    assert first.blocks == second.blocks == (genesis,)
    assert genesis.header == BlockHeader(0, 0, "0" * 64, EMPTY_ROOT, 3, 1908)
    assert genesis.hash == "00046f8ced794cc460658c67d0bf4d92190a7a85f5d91080de883a35aa33b064"
    assert genesis.transactions == ()
    assert first.balance(MINER_ADDRESS) == first.next_nonce(MINER_ADDRESS) == 0
    assert first.confirmed_txids == frozenset()
    first.validate()


def test_chain_rejects_an_alternate_genesis_even_with_valid_work(tmp_path):
    genesis = Blockchain().blocks[0]
    replacement = replace(genesis, header=replace(genesis.header, timestamp=1)).mine()
    replacement.verify()
    path = tmp_path / "chain.json"
    path.write_text(json.dumps([replacement.to_dict()]), encoding="utf-8")
    with pytest.raises(ValueError, match="expected genesis block"):
        Blockchain(path)


def test_chain_mines_and_accepts_an_independently_mined_block():
    source, receiver = Blockchain(), Blockchain()
    block = source.mine(MINER_ADDRESS, timestamp=100)
    receiver.add_block(block)
    assert receiver.blocks == source.blocks
    assert block.header.index == 1 and block.header.difficulty == 3
    assert block.transactions == (CoinbaseTransaction(MINER_ADDRESS, 50, 1),)
    assert receiver.balance(MINER_ADDRESS) == 50
    assert receiver.next_nonce(MINER_ADDRESS) == 0
    assert receiver.total_work == 2 * 16**3
    receiver.validate()


def test_chain_confirms_transfer_and_pays_fee_to_the_miner(funded_chain, transfer):
    assert funded_chain.add_transaction(transfer) == transfer.txid
    assert funded_chain.pending_transactions == (transfer,)
    assert funded_chain.balance(transfer.sender) == 50
    block = funded_chain.mine(MINER_ADDRESS, timestamp=110)
    assert block.transactions == (CoinbaseTransaction(MINER_ADDRESS, 52, 2), transfer)
    assert funded_chain.balance(transfer.sender) == 18
    assert funded_chain.balance(transfer.recipient) == 30
    assert funded_chain.balance(MINER_ADDRESS) == 52
    assert funded_chain.next_nonce(transfer.sender) == 1
    assert funded_chain.next_nonce(transfer.recipient) == 0
    assert transfer.txid in funded_chain.confirmed_txids
    assert funded_chain.pending_transactions == ()
    funded_chain.validate()


def test_chain_keeps_pending_transfers_that_still_fit_the_confirmed_state(funded_chain, transfer):
    funded_chain.add_transaction(transfer)
    funded_chain.add_block(_candidate(funded_chain, [_coinbase(funded_chain)]).mine())
    assert funded_chain.pending_transactions == (transfer,)


def test_chain_drops_pending_transfers_that_conflict_with_a_confirmed_nonce(
    funded_chain, transfer, private_key
):
    funded_chain.add_transaction(transfer)
    confirmed = Transaction.sign(private_key, MINER_ADDRESS, amount=1, fee=1, nonce=0)
    coinbase = _coinbase(funded_chain, confirmed)
    funded_chain.add_block(_candidate(funded_chain, [coinbase, confirmed]).mine())
    assert funded_chain.pending_transactions == ()
    assert transfer.txid not in funded_chain.confirmed_txids
    assert funded_chain.next_nonce(transfer.sender) == 1


@pytest.mark.parametrize(
    ("header", "reason"),
    [
        ({"previous_hash": "ab" * 32}, "previous_hash"),
        ({"index": 3}, "Invalid block index"),
        ({"difficulty": 1}, "Invalid block difficulty"),
        ({"timestamp": 99}, "timestamp precedes"),
    ],
)
def test_chain_rejects_invalid_block_context(funded_chain, header, reason):
    block = _candidate(funded_chain, [_coinbase(funded_chain)], **header).mine()
    with pytest.raises(ValueError, match=reason):
        funded_chain.add_block(block)


@pytest.mark.parametrize(
    ("updates", "reason"),
    [({"amount": 51}, "coinbase amount"), ({"amount": 49}, "coinbase amount"), ({"height": 3}, "height")],
)
def test_chain_requires_exact_reward_and_height(funded_chain, updates, reason):
    coinbase = replace(_coinbase(funded_chain), **updates)
    with pytest.raises(ValueError, match=reason):
        funded_chain.add_block(_candidate(funded_chain, [coinbase]).mine())


def test_chain_rejects_missing_coinbase(funded_chain):
    with pytest.raises(ValueError, match="First transaction must be coinbase"):
        funded_chain.add_block(_candidate(funded_chain, []).mine())


def test_chain_rejects_multiple_coinbase_transactions(funded_chain, transfer):
    first = _coinbase(funded_chain)
    second = replace(first, recipient=transfer.recipient)
    with pytest.raises(ValueError, match="exactly one coinbase"):
        funded_chain.add_block(_candidate(funded_chain, [first, second]).mine())


def test_chain_rejects_coinbase_in_wrong_position(funded_chain, transfer):
    coinbase = _coinbase(funded_chain, transfer)
    with pytest.raises(ValueError, match="First transaction must be coinbase"):
        funded_chain.add_block(_candidate(funded_chain, [transfer, coinbase]).mine())


def test_chain_cannot_spend_coinbase_in_the_block_that_creates_it(transfer):
    chain = Blockchain()
    coinbase = CoinbaseTransaction.for_block(transfer.sender, 1, [transfer])
    with pytest.raises(ValueError, match="Insufficient confirmed balance"):
        chain.add_block(_candidate(chain, [coinbase, transfer]).mine())
    assert chain.balance(transfer.sender) == 0


@pytest.mark.parametrize(("spacing", "expected"), [(4, 4), (10, 3), (21, 2)])
def test_chain_mines_with_difficulty_recalculated_at_block_eleven(spacing, expected):
    chain = Blockchain()
    for index in range(1, 11):
        block = chain.mine(MINER_ADDRESS, timestamp=100 + (index - 1) * spacing)
        assert block.header.difficulty == 3
    timestamp = chain.blocks[-1].header.timestamp + spacing
    block = chain.mine(MINER_ADDRESS, timestamp=timestamp)
    assert block.header.difficulty == expected
    assert chain.total_work == 11 * 16**3 + 16**expected
    chain.validate()


def _difficulty_history(previous_difficulty, elapsed):
    history = list(Blockchain().blocks)
    # Synthetic headers exercise the retarget rule without mining difficult fixtures.
    for index in range(1, 11):
        timestamp = 100 + (elapsed if index == 10 else 0)
        block = Block.create(index, timestamp, history[-1].hash, [], previous_difficulty)
        history.append(block)
    return history


@pytest.mark.parametrize(
    ("difficulty", "elapsed", "expected"),
    [(3, 44, 4), (3, 45, 3), (3, 180, 3), (3, 181, 2), (6, 44, 6), (1, 181, 1)],
)
def test_chain_retarget_thresholds_and_bounds_without_high_difficulty_mining(
    difficulty, elapsed, expected
):
    assert next_difficulty(_difficulty_history(difficulty, elapsed)) == expected


def test_chain_retarget_uses_only_the_immediately_preceding_window():
    history = _difficulty_history(3, 181)
    for index in range(11, 21):
        block = Block.create(index, 1000 + (index - 11) * 4, history[-1].hash, [], 2)
        history.append(block)
    assert next_difficulty(history[:-1]) == 2
    assert next_difficulty(history) == 3


def test_chain_persists_and_restores_blocks_and_confirmed_state(tmp_path, transfer):
    path = tmp_path / "node-a" / "chain.json"
    chain = Blockchain(path)
    chain.mine(transfer.sender, timestamp=100)
    chain.add_transaction(transfer)
    chain.mine(MINER_ADDRESS, timestamp=110)
    restored = Blockchain(path)
    assert restored.blocks == chain.blocks
    assert restored.total_work == chain.total_work
    assert restored.confirmed_txids == chain.confirmed_txids
    assert restored.balance(transfer.sender) == 18
    assert restored.balance(transfer.recipient) == 30
    assert restored.balance(MINER_ADDRESS) == 52
    assert restored.next_nonce(transfer.sender) == 1
    assert restored.pending_transactions == ()
    assert Blockchain(tmp_path / "node-b" / "chain.json").blocks == chain.blocks[:1]
    restored.validate()


@pytest.mark.parametrize("data", [b"[invalid", b"[]", b'{"balances":{}}'])
def test_chain_does_not_overwrite_a_corrupt_or_invalid_file(tmp_path, data):
    path = tmp_path / "chain.json"
    path.write_bytes(data)
    with pytest.raises(ValueError):
        Blockchain(path)
    assert path.read_bytes() == data


def test_failed_atomic_save_preserves_file_and_chain_state(tmp_path, transfer, monkeypatch):
    path = tmp_path / "chain.json"
    chain = Blockchain(path)
    chain.mine(transfer.sender, timestamp=100)
    chain.add_transaction(transfer)
    before = path.read_bytes()
    blocks = chain.blocks

    def fail_replace(source, target):
        assert source.parent == target.parent == tmp_path
        raise OSError("replace failed")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        chain.mine(MINER_ADDRESS, timestamp=110)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]
    assert chain.blocks == blocks
    assert chain.balance(transfer.sender) == 50
    assert chain.balance(transfer.recipient) == 0
    assert chain.next_nonce(transfer.sender) == 0
    assert chain.pending_transactions == (transfer,)


def _fund(chain, private_key, count=1):
    address = address_from_public_key(public_key_bytes(private_key))
    for _ in range(count):
        chain.mine(address, timestamp=len(chain.blocks) * 10)


def test_mining_prioritizes_eligible_fees_and_breaks_ties_by_txid(transfer, private_key):
    chain = Blockchain()
    other, _ = generate_key_pair()
    third, _ = generate_key_pair()
    for key in (private_key, other, third):
        _fund(chain, key)
    first = Transaction.sign(private_key, transfer.recipient, 1, 1, 0)
    successor = Transaction.sign(private_key, transfer.recipient, 1, 30, 1)
    tied = [Transaction.sign(key, transfer.recipient, 1, 5, 0) for key in (other, third)]
    for tx in (first, successor, *sorted(tied, key=lambda item: item.txid, reverse=True)):
        chain.add_transaction(tx)
    block = chain.mine(MINER_ADDRESS, timestamp=40)
    assert block.transactions[1:] == (*sorted(tied, key=lambda tx: tx.txid), first, successor)
    assert block.transactions[0].amount == 91


def test_receiver_accepts_valid_independent_transactions_in_another_fee_order(transfer, private_key):
    chain = Blockchain()
    other, _ = generate_key_pair()
    for key in (private_key, other):
        _fund(chain, key)
    low = Transaction.sign(private_key, transfer.recipient, 1, 1, 0)
    high = Transaction.sign(other, transfer.recipient, 1, 3, 0)
    block = _candidate(chain, [_coinbase(chain, low, high), low, high]).mine()
    chain.add_block(block)
    assert chain.blocks[-1].transactions[1:] == (low, high)


def test_full_block_skips_an_oversized_candidate_and_preserves_it(transfer, private_key):
    chain = Blockchain()
    large_key, _ = generate_key_pair()
    small_key, _ = generate_key_pair()
    _fund(chain, private_key, 4)
    for key in (large_key, small_key):
        _fund(chain, key)
    prefix = [Transaction.sign(private_key, transfer.recipient, 1, 3, nonce) for nonce in range(32)]
    large = Transaction.sign(large_key, transfer.recipient, 10, 2, 0)
    small = Transaction.sign(small_key, transfer.recipient, 1, 1, 0)
    fitting = _candidate(chain, [_coinbase(chain, *prefix, small), *prefix, small], timestamp=0)
    available = MAX_BLOCK_SIZE - fitting.size - len(str(MAX_NONCE)) + 1
    assert available > 2
    timestamp = 10**available

    for tx in [large, small, *prefix]:
        chain.add_transaction(tx)
    block = chain.mine(MINER_ADDRESS, timestamp=timestamp)
    assert block.transactions[1:] == (*prefix, small)
    assert block.size == len(block.to_json()) <= MAX_BLOCK_SIZE
    assert replace(block, header=replace(block.header, nonce=MAX_NONCE)).size == MAX_BLOCK_SIZE
    assert block.transactions[0].amount == 50 + 32 * 3 + 1
    assert chain.pending_transactions == (large,)
    next_block = chain.mine(MINER_ADDRESS, timestamp=timestamp)
    assert next_block.transactions[1:] == (large,)
    assert next_block.transactions[0].amount == 52
    assert not chain.pending_transactions
