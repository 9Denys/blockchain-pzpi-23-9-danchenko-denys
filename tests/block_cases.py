from blockchain.block import Block
from blockchain.chain import next_difficulty
from blockchain.transaction import CoinbaseTransaction


EMPTY_ROOT = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
MINER_ADDRESS = "de" * 32


def _candidate(chain, transactions, **updates):
    blocks = chain.blocks
    previous = blocks[-1]
    header = {
        "index": previous.header.index + 1,
        "timestamp": previous.header.timestamp + 10,
        "previous_hash": previous.hash,
        "difficulty": next_difficulty(blocks),
    }
    return Block.create(transactions=transactions, **(header | updates))


def _coinbase(chain, *transfers):
    return CoinbaseTransaction.for_block(MINER_ADDRESS, len(chain.blocks), transfers)
