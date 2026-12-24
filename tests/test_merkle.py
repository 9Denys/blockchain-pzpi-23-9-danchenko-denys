import pytest

from block_cases import MINER_ADDRESS
from blockchain.block import BlockHeader, LightClient
from blockchain.merkle import merkle_proof, merkle_root, root_from_proof, verify_merkle_proof


MERKLE_TXIDS = tuple(f"{index:064x}" for index in range(1, 6))


@pytest.mark.parametrize(
    ("count", "expected"),
    [
        pytest.param(
            2, "0971c8a1ce81287ccbc95aa4f171a5f807fb13ea2118f56b99769459a64906ad", id="even"
        ),
        pytest.param(
            3, "77adc9754dec55d3fe4522dd760860d4cccdc2c0ec3fa12ad6a65c65099f6097", id="odd"
        ),
    ],
)
def test_merkle_root_matches_known_vectors(count, expected):
    assert merkle_root(MERKLE_TXIDS[:count]) == expected


def test_merkle_proof_matches_tree():
    count, index = 5, 4
    txids = MERKLE_TXIDS[:count]
    proof = merkle_proof(txids, index)
    assert merkle_proof(txids, txids[index]) == proof
    assert root_from_proof(txids[index], proof) == merkle_root(txids)
    assert verify_merkle_proof(txids[index], proof, merkle_root(txids))
    assert len(proof["path"]) == (count - 1).bit_length()


def test_merkle_proof_rejects_tampering():
    txids = MERKLE_TXIDS[:5]
    txid = txids[-1]
    proof = merkle_proof(txids, txid)
    proof["path"][0]["hash"] = "00" * 32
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
