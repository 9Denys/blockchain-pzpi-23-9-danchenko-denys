from dataclasses import replace

import pytest

from blockchain.mempool import Mempool
from blockchain.transaction import Transaction


@pytest.fixture
def confirmed_state(transfer):
    return {"balances": {transfer.sender: 100}, "next_nonces": {}, "confirmed_txids": set()}


def test_mempool_rejects_an_invalid_signature(transfer, confirmed_state):
    pool = Mempool()
    with pytest.raises(ValueError, match="Invalid transaction signature"):
        pool.add(replace(transfer, signature="00" * 64), **confirmed_state)
    assert pool.transactions == ()


def test_mempool_reserves_fees_from_pending_transactions(transfer, private_key, confirmed_state):
    pool = Mempool()
    pool.add(transfer, **confirmed_state)
    too_large = Transaction.sign(private_key, transfer.recipient, amount=69, fee=0, nonce=1)
    with pytest.raises(ValueError, match="Insufficient available balance"):
        pool.add(too_large, **confirmed_state)

    exact_balance = Transaction.sign(private_key, transfer.recipient, amount=67, fee=1, nonce=1)
    pool.add(exact_balance, **confirmed_state)
    assert pool.transactions == (transfer, exact_balance)


def test_mempool_rejects_a_nonce_gap(transfer, private_key, confirmed_state):
    gap = Transaction.sign(private_key, transfer.recipient, amount=1, fee=0, nonce=1)
    with pytest.raises(ValueError, match="Invalid nonce: expected 0"):
        Mempool().add(gap, **confirmed_state)


def test_mempool_rejects_a_pending_duplicate(transfer, confirmed_state):
    pool = Mempool()
    pool.add(transfer, **confirmed_state)
    with pytest.raises(ValueError, match="already in the mempool"):
        pool.add(Transaction.from_json(transfer.to_json()), **confirmed_state)
    assert pool.transactions == (transfer,)


def test_mempool_checks_confirmed_transaction_ids(transfer, confirmed_state):
    confirmed_state["confirmed_txids"].add(transfer.txid)
    with pytest.raises(ValueError, match="already confirmed"):
        Mempool().add(transfer, **confirmed_state)
