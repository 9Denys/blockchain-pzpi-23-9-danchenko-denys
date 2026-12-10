from collections import deque
from collections.abc import Sequence
from heapq import heappop, heappush
from os import fsync
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from time import time

from .block import GENESIS_HEADER, RETARGET_INTERVAL, Block, retarget_difficulty, verify_header_link
from .mempool import Mempool
from .transaction import CoinbaseTransaction, Transaction, canonical_json, decode_json, validate_hex


GENESIS_BLOCK = Block(GENESIS_HEADER, (), GENESIS_HEADER.hash)


def next_difficulty(blocks: Sequence[Block]) -> int:
    """Calculate the next difficulty from an accepted chain prefix."""
    start = blocks[max(0, len(blocks) - RETARGET_INTERVAL)].header
    return retarget_difficulty(blocks[-1].header, start)


def _apply_block(
    blocks: Sequence[Block],
    block: Block,
    balances: dict[str, int],
    next_nonces: dict[str, int],
    confirmed_txids: set[str],
) -> None:
    """Validate a block while applying it to an unpublished state."""
    if not isinstance(block, Block):
        raise ValueError("Expected a block")
    header = block.header
    verify_header_link(header, blocks[-1].header, next_difficulty(blocks))
    block.verify()

    if not block.transactions or not isinstance(block.transactions[0], CoinbaseTransaction):
        raise ValueError("First transaction must be coinbase")
    coinbase = block.transactions[0]
    transfers = block.transactions[1:]
    if any(isinstance(transfer, CoinbaseTransaction) for transfer in transfers):
        raise ValueError("Block must contain exactly one coinbase transaction")
    if coinbase.height != header.index:
        raise ValueError("Coinbase height does not match the block index")
    expected_reward = CoinbaseTransaction.for_block(coinbase.recipient, header.index, transfers)
    if coinbase.amount != expected_reward.amount:
        raise ValueError(f"Incorrect coinbase amount: expected {expected_reward.amount}")

    for transfer in transfers:
        transfer.verify()
        sender = transfer.sender
        nonce = next_nonces.get(sender, 0)
        if transfer.nonce != nonce:
            raise ValueError(f"Invalid transfer nonce: expected {nonce}, got {transfer.nonce}")
        txid = transfer.txid
        if txid in confirmed_txids:
            raise ValueError("Transaction is already confirmed")
        balance = balances.get(sender, 0)
        cost = transfer.amount + transfer.fee
        if balance < cost:
            raise ValueError("Insufficient confirmed balance for amount and fee")

        balances[sender] = balance - cost
        balances[transfer.recipient] = balances.get(transfer.recipient, 0) + transfer.amount
        next_nonces[sender] = nonce + 1
        confirmed_txids.add(txid)

    balances[coinbase.recipient] = balances.get(coinbase.recipient, 0) + coinbase.amount
    confirmed_txids.add(coinbase.txid)


def _replay(blocks: Sequence[Block]) -> tuple[dict[str, int], dict[str, int], set[str]]:
    if not blocks or blocks[0] != GENESIS_BLOCK:
        raise ValueError("Chain must start with the expected genesis block")
    blocks[0].verify()
    accepted = [blocks[0]]
    balances: dict[str, int] = {}
    next_nonces: dict[str, int] = {}
    confirmed_txids: set[str] = set()
    for block in blocks[1:]:
        try:
            _apply_block(accepted, block, balances, next_nonces, confirmed_txids)
        except ValueError as error:
            raise ValueError(f"Block {len(accepted)}: {error}") from error
        accepted.append(block)
    return balances, next_nonces, confirmed_txids


def _save_blocks(path: Path, blocks: Sequence[Block]) -> None:
    data = canonical_json([block.to_dict() for block in blocks])
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            output.write(data)
            output.flush()
            fsync(output.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _parse_blocks(records: object) -> list[Block]:
    if not isinstance(records, list):
        raise ValueError("Chain JSON must be an array of blocks")
    return [Block.from_dict(record) for record in records]


def chain_work(blocks: Sequence[Block]) -> int:
    return sum(16**block.header.difficulty for block in blocks)


class Blockchain:
    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path).absolute() if path is not None else None
        self._lock = Lock()
        self._mempool = Mempool()
        self._blocks = [GENESIS_BLOCK]
        if self._path is not None:
            try:
                data = decode_json(self._path.read_bytes())
            except FileNotFoundError:
                pass
            else:
                self._blocks = _parse_blocks(data)
        self._balances, self._next_nonces, self._confirmed_txids = _replay(self._blocks)

    @property
    def blocks(self) -> tuple[Block, ...]:
        with self._lock:
            return tuple(self._blocks)

    @property
    def pending_transactions(self) -> tuple[Transaction, ...]:
        with self._lock:
            return self._mempool.transactions

    @property
    def confirmed_txids(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._confirmed_txids)

    @property
    def total_work(self) -> int:
        return chain_work(self.blocks)

    def balance(self, address: str) -> int:
        return self.account(address)[0]

    def next_nonce(self, address: str) -> int:
        return self.account(address)[1]

    def account(self, address: str) -> tuple[int, int]:
        validate_hex("Address", address, 32)
        with self._lock:
            return self._balances.get(address, 0), self._next_nonces.get(address, 0)

    def add_transaction(self, transaction: Transaction) -> str:
        with self._lock:
            return self._mempool.add(
                transaction,
                balances=self._balances,
                next_nonces=self._next_nonces,
                confirmed_txids=self._confirmed_txids,
            )

    def mine(self, recipient: str, *, timestamp: int | None = None) -> Block:
        with self._lock:
            previous = self._blocks[-1]
            index = len(self._blocks)
            if timestamp is None:
                timestamp = max(int(time()), previous.header.timestamp)
            if type(timestamp) is not int or timestamp < previous.header.timestamp:
                raise ValueError("Block timestamp must be an integer at or after the previous block")
            candidate = self._select_block(recipient, index, timestamp, previous.hash)

        block = candidate.mine()
        self.add_block(block)
        return block

    def _select_block(self, recipient: str, index: int, timestamp: int, previous_hash: str) -> Block:
        difficulty = next_difficulty(self._blocks)

        def build(transfers: list[Transaction]) -> Block:
            coinbase = CoinbaseTransaction.for_block(recipient, index, transfers)
            return Block.create(index, timestamp, previous_hash, (coinbase, *transfers), difficulty)

        # Admission reserves each sender's balance for its contiguous queue.
        # Any prefix of that queue remains affordable when mining.
        queues: dict[str, deque[Transaction]] = {}
        for transaction in self._mempool.transactions:
            queues.setdefault(transaction.sender, deque()).append(transaction)
        ready = []
        for sender, queue in queues.items():
            first = queue[0]
            if first.nonce == self._next_nonces.get(sender, 0):
                heappush(ready, (-first.fee, first.txid, sender))

        selected: list[Transaction] = []
        candidate = build(selected)
        while ready:
            _, _, sender = heappop(ready)
            queue = queues[sender]
            transaction = queue.popleft()
            trial = build([*selected, transaction])
            if not trial.fits_mining_budget():
                continue
            selected.append(transaction)
            candidate = trial
            if queue and queue[0].nonce == transaction.nonce + 1:
                successor = queue[0]
                heappush(ready, (-successor.fee, successor.txid, sender))
        return candidate

    def add_block(self, block: Block) -> None:
        with self._lock:
            balances = self._balances.copy()
            next_nonces = self._next_nonces.copy()
            confirmed_txids = self._confirmed_txids.copy()
            _apply_block(self._blocks, block, balances, next_nonces, confirmed_txids)
            self._commit([*self._blocks, block], balances, next_nonces, confirmed_txids, [])

    def adopt_best_chain(self, candidates: dict[str, object]) -> dict:
        """Replay peer snapshots, then compare with the current tip under the lock."""
        errors = {}
        best = None
        best_work = 0
        for source, records in candidates.items():
            try:
                blocks = _parse_blocks(records)
                state = _replay(blocks)
            except ValueError as error:
                errors[source] = str(error)
                continue
            work = chain_work(blocks)
            if work > best_work:
                best, best_work = (blocks, state), work

        with self._lock:
            local_work = chain_work(self._blocks)
            replaced = best is not None and best_work > local_work
            restored, rejected = [], {}
            if replaced:
                blocks, state = best
                common = 0
                for local, remote in zip(self._blocks, blocks):
                    if local.hash != remote.hash:
                        break
                    common += 1
                orphaned = [
                    tx for block in self._blocks[common:] for tx in block.transactions
                    if isinstance(tx, Transaction)
                ]
                restored, rejected = self._commit(blocks, *state, orphaned)
            tip = self._blocks[-1]
            return {
                "replaced": replaced, "tip": tip.hash, "height": tip.header.index,
                "total_work": best_work if replaced else local_work,
                "restored_txids": restored, "rejected": rejected, "errors": errors,
            }

    def _commit(
        self, blocks: list[Block], balances: dict[str, int], next_nonces: dict[str, int],
        confirmed_txids: set[str], orphaned: list[Transaction],
    ) -> tuple[list[str], dict[str, str]]:
        """Prepare the new queue and disk snapshot before publishing any changes."""
        pending = Mempool()
        orphan_ids = {tx.txid for tx in orphaned}
        remaining = {
            tx.txid: tx for tx in (*orphaned, *self._mempool.transactions)
            if tx.txid not in confirmed_txids
        }
        restored, rejected = [], {}
        while remaining:
            deferred = {}
            for txid, tx in remaining.items():
                try:
                    pending.add(tx, balances=balances, next_nonces=next_nonces,
                                confirmed_txids=confirmed_txids)
                except ValueError as error:
                    rejected[txid] = str(error)
                    deferred[txid] = tx
                else:
                    rejected.pop(txid, None)
                    if txid in orphan_ids:
                        restored.append(txid)
            if len(deferred) == len(remaining):
                break
            remaining = deferred

        if self._path is not None:
            _save_blocks(self._path, blocks)
        self._blocks = blocks
        self._balances = balances
        self._next_nonces = next_nonces
        self._confirmed_txids = confirmed_txids
        self._mempool = pending
        return restored, rejected

    def validate(self) -> None:
        _replay(self.blocks)

    def save(self, path: str | Path | None = None) -> None:
        target = Path(path) if path is not None else self._path
        if target is None:
            raise ValueError("A path is required to save the chain")
        with self._lock:
            _save_blocks(target, self._blocks)
