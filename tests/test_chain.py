from dataclasses import replace

import pytest

from block_cases import EMPTY_ROOT, MINER_ADDRESS, _candidate, _coinbase
from blockchain.block import MAX_BLOCK_SIZE, MAX_NONCE, BlockHeader
from blockchain.chain import Blockchain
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


def test_chain_rejects_an_inflated_miner_reward(funded_chain):
    coinbase = replace(_coinbase(funded_chain), amount=51)
    with pytest.raises(ValueError, match="coinbase amount"):
        funded_chain.add_block(_candidate(funded_chain, [coinbase]).mine())


def test_chain_mines_with_difficulty_recalculated_at_block_eleven():
    spacing, expected = 4, 4
    chain = Blockchain()
    for index in range(1, 11):
        block = chain.mine(MINER_ADDRESS, timestamp=100 + (index - 1) * spacing)
        assert block.header.difficulty == 3
    timestamp = chain.blocks[-1].header.timestamp + spacing
    block = chain.mine(MINER_ADDRESS, timestamp=timestamp)
    assert block.header.difficulty == expected
    assert chain.total_work == 11 * 16**3 + 16**expected
    chain.validate()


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
