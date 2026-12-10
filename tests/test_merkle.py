from dataclasses import replace

import pytest

from block_cases import EMPTY_ROOT, MINER_ADDRESS
from blockchain.block import BlockHeader, LightClient
from blockchain.chain import Blockchain
from blockchain.merkle import merkle_proof, merkle_root, root_from_proof, verify_merkle_proof


MERKLE_TXIDS = tuple(f"{index:064x}" for index in range(1, 7))


@pytest.mark.parametrize(
    ("count", "expected"),
    [
        pytest.param(0, EMPTY_ROOT, id="empty"),
        pytest.param(
            1, "1fd4247443c9440cb3c48c28851937196bc156032d70a96c98e127ecb347e45f", id="single"
        ),
        pytest.param(
            2, "0971c8a1ce81287ccbc95aa4f171a5f807fb13ea2118f56b99769459a64906ad", id="even"
        ),
        pytest.param(
            3, "77adc9754dec55d3fe4522dd760860d4cccdc2c0ec3fa12ad6a65c65099f6097", id="odd"
        ),
        pytest.param(
            5, "10059b7f0957c5b22a5f4eb9cedbcb166b0296fb7b28701be532b010dc58d881", id="odd-twice"
        ),
        pytest.param(
            6, "b039285aee3e99a744674bff499e73c2e3e472bcb7f98ae27d64f5a0d83f7d39", id="odd-middle"
        ),
    ],
)
def test_merkle_root_matches_known_vectors(count, expected):
    assert merkle_root(MERKLE_TXIDS[:count]) == expected


def test_merkle_root_depends_on_transaction_order():
    first, second = MERKLE_TXIDS[:2]
    reversed_root = merkle_root([second, first])
    assert reversed_root == "c252e1663c224a96b4b4a7e626e2a95a67645f11a799a5ec6500ed5513a7517b"
    assert reversed_root != merkle_root([first, second])


def test_merkle_root_changes_when_a_transaction_changes(transfer):
    modified = replace(transfer, amount=transfer.amount + 1)
    assert merkle_root([transfer.txid]) != merkle_root([modified.txid])


def test_merkle_root_rejects_a_malformed_transaction_id():
    with pytest.raises(ValueError, match="Transaction ID"):
        merkle_root(["ab"])


@pytest.mark.parametrize(("count", "index"), [(1, 0), (4, 1), (5, 1), (5, 4), (6, 5)])
def test_merkle_proof_matches_tree(count, index):
    txids = MERKLE_TXIDS[:count]
    proof = merkle_proof(txids, index)
    assert merkle_proof(txids, txids[index]) == proof
    assert root_from_proof(txids[index], proof) == merkle_root(txids)
    assert verify_merkle_proof(txids[index], proof, merkle_root(txids))
    assert len(proof["path"]) == (count - 1).bit_length()


def test_merkle_proof_rejects_unknown_transaction():
    for target in (4, -1, True, "ab" * 32):
        with pytest.raises(ValueError, match="Unknown transaction"):
            merkle_proof(MERKLE_TXIDS[:4], target)


@pytest.mark.parametrize("change", ["txid", "sibling", "side", "short_path", "count", "index"])
def test_merkle_proof_rejects_tampering(change):
    txids = MERKLE_TXIDS[:5]
    txid = txids[-1]
    proof = merkle_proof(txids, txid)
    if change == "txid":
        txid = txids[0]
    elif change == "sibling":
        proof["path"][0]["hash"] = "00" * 32
    elif change == "side":
        proof["path"][0]["side"] = "left"
    elif change == "short_path":
        proof["path"].pop()
    elif change == "count":
        proof["leaf_count"] = True
    else:
        proof["index"] = 5
    assert not verify_merkle_proof(txid, proof, merkle_root(txids))


@pytest.mark.anyio
async def test_light_client_uses_headers_and_merkle_proof_from_http(api_nodes, transfer):
    client, _, _ = api_nodes
    await client.post("/mine", json={"recipient": transfer.sender})
    await client.post("/transactions", json=transfer.to_dict())
    block = (await client.post("/mine", json={"recipient": MINER_ADDRESS})).json()
    records = (await client.get("/headers")).json()["headers"]
    light = LightClient(records)
    body = (await client.get(f"/blocks/2/proof/{transfer.txid}")).json()
    assert light.verify_inclusion(**body)
    assert body["block_hash"] == block["hash"]
    assert not light.verify_inclusion("ab" * 32, transfer.txid, body["proof"])
    assert all(type(header) is BlockHeader for header in light.headers)
    assert all(not hasattr(header, "transactions") for header in light.headers)
    assert not hasattr(light, "__dict__")
    for path in (f"/blocks/3/proof/{transfer.txid}", "/blocks/2/proof/" + "ab" * 32):
        assert (await client.get(path)).status_code == 404


@pytest.mark.parametrize("change", ["genesis", "previous_hash", "index", "timestamp", "difficulty", "nonce"])
def test_light_client_rejects_invalid_headers(change):
    chain = Blockchain()
    block = chain.mine(MINER_ADDRESS, timestamp=100)
    headers = [item.header.to_dict() for item in chain.blocks]
    if change == "genesis":
        headers[0]["nonce"] = 0
    elif change == "previous_hash":
        headers[1]["previous_hash"] = "ab" * 32
    elif change == "index":
        headers[1]["index"] = 7
    elif change == "timestamp":
        headers[1]["timestamp"] = True
    elif change == "difficulty":
        headers[1]["difficulty"] = 1
    else:
        nonce = block.header.nonce + 1
        while replace(block.header, nonce=nonce).hash.startswith("000"):
            nonce += 1
        headers[1]["nonce"] = nonce
    with pytest.raises(ValueError):
        LightClient(headers)


def test_light_client_validates_expected_difficulty_after_retarget():
    chain = Blockchain()
    for index in range(11):
        chain.mine(MINER_ADDRESS, timestamp=100 + 21 * index)
    records = [block.header.to_dict() for block in chain.blocks]
    assert LightClient(records).headers[-1].difficulty == 2
    records[-1] = replace(chain.blocks[-1], header=replace(chain.blocks[-1].header, difficulty=1)).mine().header.to_dict()
    with pytest.raises(ValueError, match="difficulty"):
        LightClient(records)
