from collections.abc import Mapping, Set
from threading import Lock

from .transaction import Transaction


class Mempool:
    def __init__(self) -> None:
        self._transactions: dict[str, Transaction] = {}
        self._lock = Lock()

    @property
    def transactions(self) -> tuple[Transaction, ...]:
        with self._lock:
            return tuple(self._transactions.values())

    def add(
        self,
        transaction: Transaction,
        *,
        balances: Mapping[str, int],
        next_nonces: Mapping[str, int],
        confirmed_txids: Set[str],
    ) -> str:
        """Validate against a confirmed state snapshot and enqueue a transfer."""
        if not isinstance(transaction, Transaction):
            raise ValueError("Mempool accepts only signed transfers")
        transaction.verify()
        txid = transaction.txid
        sender = transaction.sender
        confirmed_nonce = next_nonces.get(sender, 0)
        balance = balances.get(sender, 0)

        if type(confirmed_nonce) is not int or confirmed_nonce < 0:
            raise ValueError("Confirmed next nonce must be a non-negative integer")
        if type(balance) is not int or balance < 0:
            raise ValueError("Confirmed balance must be a non-negative integer")

        if transaction.nonce < confirmed_nonce:
            raise ValueError(f"Stale nonce: confirmed next nonce is {confirmed_nonce}")
        if txid in confirmed_txids:
            raise ValueError("Transaction is already confirmed")

        with self._lock:
            if txid in self._transactions:
                raise ValueError("Transaction is already in the mempool")

            pending = [tx for tx in self._transactions.values() if tx.sender == sender]
            expected_nonce = confirmed_nonce + len(pending)
            if transaction.nonce != expected_nonce:
                raise ValueError(f"Invalid nonce: expected {expected_nonce}")

            reserved = sum(tx.amount + tx.fee for tx in pending)
            if transaction.amount + transaction.fee > balance - reserved:
                raise ValueError("Insufficient available balance for amount and fee")

            self._transactions[txid] = transaction
        return txid
