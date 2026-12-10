from dataclasses import replace
from pathlib import Path
import json

import pytest

from block_cases import MINER_ADDRESS, _candidate, _coinbase
from blockchain.block import MAX_BLOCK_SIZE, Block
from blockchain.chain import Blockchain
from blockchain.transaction import Transaction
from blockchain.wallet import address_from_public_key
from node import create_app


def _records(chain):
    return [block.to_dict() for block in chain.blocks]


def test_shorter_valid_chain_with_more_work_wins():
    harder, longer = Blockchain(), Blockchain()
    for height in range(1, 12):
        harder.mine(MINER_ADDRESS, timestamp=100 + 4 * height)
    for height in range(1, 13):
        longer.mine(MINER_ADDRESS, timestamp=100 + 21 * height)
    assert len(harder.blocks) < len(longer.blocks)
    assert harder.total_work == 110592 and longer.total_work == 45568
    result = longer.adopt_best_chain({"other": _records(harder)})
    assert result["replaced"] and longer.blocks == harder.blocks
    longer.validate()


def test_consensus_keeps_local_tip_at_equal_work():
    a, b = Blockchain(), Blockchain()
    a.mine(MINER_ADDRESS, timestamp=100)
    b.mine(MINER_ADDRESS, timestamp=101)
    original = a.blocks
    result = a.adopt_best_chain({"equal": _records(b)})
    assert not result["replaced"] and a.blocks == original != b.blocks


def test_fork_rebuilds_orphaned_and_pending_transfers_in_nonce_order(transfer, private_key):
    local, winner = Blockchain(), Blockchain()
    winner.add_block(local.mine(transfer.sender, timestamp=100))
    local.add_transaction(transfer)
    local.mine(MINER_ADDRESS, timestamp=110)
    following = Transaction.sign(private_key, transfer.recipient, 5, 1, 1)
    local.add_transaction(following)
    winner.mine(MINER_ADDRESS, timestamp=111)
    winner.mine(MINER_ADDRESS, timestamp=112)
    result = local.adopt_best_chain({"winner": _records(winner)})
    assert result["restored_txids"] == [transfer.txid]
    assert result["rejected"] == {}
    assert local.pending_transactions == (transfer, following)
    local.mine(MINER_ADDRESS, timestamp=113)
    assert local.next_nonce(transfer.sender) == 2


@pytest.mark.parametrize("same_transfer", [True, False])
def test_fork_does_not_restore_confirmed_or_conflicting_transfers(transfer, private_key, same_transfer):
    local, winner = Blockchain(), Blockchain()
    winner.add_block(local.mine(transfer.sender, timestamp=100))
    local.add_transaction(transfer)
    local.mine(MINER_ADDRESS, timestamp=101)
    competing = transfer if same_transfer else Transaction.sign(private_key, MINER_ADDRESS, 49, 1, 0)
    winner.add_transaction(competing)
    winner.mine(MINER_ADDRESS, timestamp=102)
    winner.mine(MINER_ADDRESS, timestamp=103)
    result = local.adopt_best_chain({"winner": _records(winner)})
    assert local.pending_transactions == ()
    assert result["replaced"] and result["restored_txids"] == []
    assert (transfer.txid in result["rejected"]) == (not same_transfer)


def test_failed_fork_commit_preserves_chain_mempool_and_disk(tmp_path, transfer, monkeypatch):
    path = tmp_path / "node.json"
    local, winner = Blockchain(path), Blockchain()
    winner.add_block(local.mine(transfer.sender, timestamp=100))
    local.add_transaction(transfer)
    winner.mine(MINER_ADDRESS, timestamp=111)
    before = local.blocks, local.confirmed_txids, local.balance(transfer.sender), path.read_bytes()

    def fail_replace(source, target):
        raise OSError("replace failed")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        local.adopt_best_chain({"peer": _records(winner)})
    assert before == (local.blocks, local.confirmed_txids, local.balance(transfer.sender), path.read_bytes())
    assert local.pending_transactions == (transfer,)


@pytest.mark.anyio
async def test_api_operations_relay_valid_data_only_and_restart(api_nodes, tmp_path, transfer):
    client, calls, apps = api_nodes
    other = "http://127.0.0.1:8002"
    wallet = (await client.post("/wallet")).json()
    assert address_from_public_key(bytes.fromhex(wallet["public_key"])) == wallet["address"]
    assert len(bytes.fromhex(wallet["private_key"])) == 32
    assert (await client.get("/docs")).status_code == 200
    assert (await client.get("/validate")).json()["valid"]
    block = (await client.post("/mine", json={"recipient": transfer.sender})).json()
    assert (await client.get(other + "/chain")).json()["height"] == 0
    assert (await client.post(other + "/blocks", json=block)).json()["status"] == "accepted"
    assert (await client.post("/peers", json={"url": other})).is_success
    assert (await client.post(other + "/peers", json={"url": "http://localhost:8001"})).is_success

    for payload in (replace(transfer, signature="00" * 64).to_dict(),
                    {**transfer.to_dict(), "private_key": "unexpected"}):
        assert (await client.post("/transactions", json=payload)).status_code == 422
    assert (8002, "POST", "/transactions") not in calls
    assert (await client.post("/transactions", json=transfer.to_dict())).json()["txid"] == transfer.txid
    assert (await client.get(other + "/mempool")).json()["transactions"] == [transfer.to_dict()]
    delivered = calls.count((8002, "POST", "/transactions"))
    assert delivered == 1
    assert (await client.post("/transactions", json=transfer.to_dict())).status_code == 422
    assert calls.count((8002, "POST", "/transactions")) == delivered
    second = (await client.post("/mine", json={"recipient": MINER_ADDRESS})).json()
    assert (await client.get(other + "/chain")).json()["tip"] == second["hash"]
    delivered = calls.count((8002, "POST", "/blocks"))
    assert (await client.post("/blocks", json=second)).json()["status"] == "known"
    assert calls.count((8002, "POST", "/blocks")) == delivered
    apps[8002] = create_app(8002, tmp_path / "8002.json")
    assert (await client.get(other + "/balance/" + transfer.sender)).json() == {"balance": 18, "next_nonce": 1}
    assert (await client.get(other + "/mempool")).json()["transactions"] == []


@pytest.mark.anyio
async def test_api_block_from_another_branch_triggers_sync(api_nodes):
    client, _, _ = api_nodes
    other = "http://127.0.0.1:8002"
    await client.post("/mine", json={"recipient": MINER_ADDRESS})
    await client.post(other + "/mine", json={"recipient": "01" * 32})
    second = (await client.post(other + "/mine", json={"recipient": "02" * 32})).json()
    await client.post("/peers", json={"url": other})
    assert (await client.post("/blocks", json=second)).json()["status"] == "synchronized"
    assert (await client.get("/chain")).json() == (await client.get(other + "/chain")).json()


@pytest.mark.anyio
async def test_api_offline_neighbor_does_not_lose_accepted_data(api_nodes, transfer):
    client, _, _ = api_nodes
    offline = "http://127.0.0.1:8003"
    assert (await client.post("/peers", json={"url": offline})).is_success
    assert (await client.post("/mine", json={"recipient": transfer.sender})).is_success
    assert (await client.post("/transactions", json=transfer.to_dict())).is_success
    result = (await client.post("/sync")).json()
    assert not result["replaced"] and offline in result["errors"]
    assert (await client.get("/mempool")).json()["transactions"] == [transfer.to_dict()]


@pytest.mark.anyio
async def test_sync_replays_peer_blocks_even_when_peer_claims_more_work(api_nodes, transfer):
    from fastapi import FastAPI

    client, _, apps = api_nodes
    other = "http://127.0.0.1:8002"
    await client.post("/mine", json={"recipient": transfer.sender})
    before = (await client.get("/chain")).json()
    chain = Blockchain()
    chain.add_block(Block.from_dict(before["blocks"][-1]))
    invalid = replace(transfer, signature="00" * 64)
    block = _candidate(chain, [_coinbase(chain, invalid), invalid]).mine()
    assert (await client.post("/blocks", json=block.to_dict())).status_code == 422
    apps[8002] = FastAPI()

    @apps[8002].get("/chain")
    def peer_snapshot():
        return {"blocks": [*before["blocks"], block.to_dict()], "total_work": 10**18, "height": 999}

    await client.post("/peers", json={"url": other})
    result = (await client.post("/sync")).json()
    assert not result["replaced"] and "signature" in result["errors"][other]
    assert (await client.get("/chain")).json() == before


def test_mining_on_a_stale_tip_cannot_overwrite_a_concurrent_sync(monkeypatch, transfer):
    local, winner = Blockchain(), Blockchain()
    local.mine(transfer.sender, timestamp=100)
    winner.add_block(local.blocks[-1])
    winner.mine(MINER_ADDRESS, timestamp=110)
    local.add_transaction(transfer)
    mine = Block.mine

    def mine_during_sync(candidate):
        block = mine(candidate)
        assert local.adopt_best_chain({"winner": _records(winner)})["replaced"]
        return block

    monkeypatch.setattr(Block, "mine", mine_during_sync)
    with pytest.raises(ValueError, match="index"):
        local.mine(MINER_ADDRESS, timestamp=120)
    assert local.blocks == winner.blocks
    assert local.pending_transactions == (transfer,)


@pytest.mark.anyio
async def test_sync_of_a_lagging_node_uses_best_valid_peer(api_nodes, tmp_path):
    client, _, apps = api_nodes
    other, best = ("http://127.0.0.1:8002", "http://127.0.0.1:8003")
    apps[8003] = create_app(8003, tmp_path / "8003.json")
    await client.post(other + "/mine", json={"recipient": MINER_ADDRESS})
    for _ in range(2):
        await client.post(best + "/mine", json={"recipient": "01" * 32})
    for url in (other, best):
        await client.post("/peers", json={"url": url})
    target = (await client.get(best + "/chain")).json()
    result = (await client.post("/sync")).json()
    assert result["replaced"] and result["total_work"] == 3 * 16**3
    assert (await client.get("/chain")).json() == target


@pytest.mark.anyio
async def test_oversized_block_is_rejected_on_receive_sync_and_reload(
    api_nodes, transfer, private_key, tmp_path
):
    from fastapi import FastAPI

    client, _, apps = api_nodes
    other = "http://127.0.0.1:8002"
    await client.post("/mine", json={"recipient": transfer.sender})
    before = (await client.get("/chain")).json()
    chain = Blockchain()
    chain.add_block(Block.from_dict(before["blocks"][-1]))
    transfers = [Transaction.sign(private_key, transfer.recipient, 1, 0, n) for n in range(40)]
    candidate = _candidate(chain, [_coinbase(chain, *transfers), *transfers])
    # Mine the header independently to build an incoming block that violates only size.
    header = candidate.header
    while not header.hash.startswith("000"):
        header = replace(header, nonce=header.nonce + 1)
    block = replace(candidate, header=header, hash=header.hash)
    assert block.size > MAX_BLOCK_SIZE
    block.verify_pow()
    response = await client.post("/blocks", json=block.to_dict())
    assert response.status_code == 422 and "16384-byte limit" in response.json()["detail"]
    records = [*before["blocks"], block.to_dict()]
    apps[8002] = FastAPI()

    @apps[8002].get("/chain")
    def snapshot():
        return {"blocks": records}

    await client.post("/peers", json={"url": other})
    result = (await client.post("/sync")).json()
    assert not result["replaced"] and "16384-byte limit" in result["errors"][other]
    assert (await client.get("/chain")).json() == before

    file = tmp_path / "oversized.json"
    file.write_text(json.dumps(records), encoding="utf-8")
    with pytest.raises(ValueError, match="16384-byte limit"):
        Blockchain(file)
