from functools import partial

import httpx
import pytest

from blockchain.chain import Blockchain
from blockchain.transaction import Transaction
from blockchain.wallet import address_from_public_key, generate_key_pair
from node import create_app


@pytest.fixture
def private_key():
    key, _ = generate_key_pair()
    return key


@pytest.fixture
def transfer(private_key):
    _, recipient_key = generate_key_pair()
    recipient = address_from_public_key(recipient_key)
    return Transaction.sign(private_key, recipient, amount=30, fee=2, nonce=0)


@pytest.fixture
def funded_chain(transfer):
    chain = Blockchain()
    chain.mine(transfer.sender, timestamp=100)
    return chain


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def api_nodes(tmp_path, monkeypatch, anyio_backend):
    apps = {port: create_app(port, tmp_path / f"{port}.json") for port in (8001, 8002)}
    calls = []

    async def dispatch(request):
        port = request.url.port
        calls.append((port, request.method, request.url.path))
        if port not in apps:
            raise httpx.ConnectError("Peer is offline", request=request)
        return await httpx.ASGITransport(app=apps[port]).handle_async_request(request)

    client_class = httpx.AsyncClient
    transport = httpx.MockTransport(dispatch)
    monkeypatch.setattr(httpx, "AsyncClient", partial(client_class, transport=transport))
    async with client_class(transport=transport, base_url="http://127.0.0.1:8001") as client:
        yield client, calls, apps
