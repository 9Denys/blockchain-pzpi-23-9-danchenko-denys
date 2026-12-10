import argparse
import logging
import os
import re
from pathlib import Path

import httpx
import uvicorn
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from blockchain.block import Block
from blockchain.chain import GENESIS_BLOCK, Blockchain, chain_work
from blockchain.merkle import merkle_proof
from blockchain.transaction import Transaction, decode_json
from blockchain.wallet import address_from_public_key, generate_key_pair


TIMEOUT = 3.0
logger = logging.getLogger(__name__)


def peer_url(value: str) -> str:
    match = re.fullmatch(r"http://(?:127\.0\.0\.1|localhost):([0-9]{1,5})/?", value)
    if not match or not 1 <= int(match[1]) <= 65535:
        raise ValueError("Expected a local HTTP peer URL with an explicit port")
    return f"http://127.0.0.1:{int(match[1])}"


def body_example(example: dict) -> dict:
    return {"requestBody": {"required": True, "content": {
        "application/json": {"schema": {"type": "object"}, "example": example}
    }}}


async def string_field(request: Request, name: str) -> str:
    data = decode_json(await request.body())
    if not isinstance(data, dict) or data.keys() != {name} or not isinstance(data[name], str):
        raise ValueError(f"Expected exactly one string field: {name}")
    return data[name]


def create_app(port: int, data_file: Path, peers=()) -> FastAPI:
    own_url = peer_url(f"http://127.0.0.1:{port}")
    neighbors = {peer_url(url) for url in peers} - {own_url}
    data_file = Path(data_file)
    chain = Blockchain(data_file)
    if not data_file.exists():
        chain.save()
    app = FastAPI(title="Blockchain")

    @app.exception_handler(ValueError)
    async def invalid_data(request: Request, error: ValueError):
        return JSONResponse({"detail": str(error)}, status_code=422)

    @app.exception_handler(OSError)
    async def storage_error(request: Request, error: OSError):
        return JSONResponse({"detail": "Local chain storage is unavailable"}, status_code=503)

    async def broadcast(route: str, payload: dict):
        async with httpx.AsyncClient(timeout=TIMEOUT, trust_env=False) as client:
            for url in sorted(neighbors):
                try:
                    await client.post(url + route, json=payload)
                except httpx.RequestError as error:
                    logger.warning("Delivery to %s failed: %s", url, type(error).__name__)

    async def synchronize(tasks: BackgroundTasks):
        candidates, errors = {}, {}
        async with httpx.AsyncClient(timeout=TIMEOUT, trust_env=False) as client:
            for url in sorted(neighbors):
                try:
                    response = await client.get(url + "/chain")
                    response.raise_for_status()
                    snapshot = decode_json(response.content)
                    if not isinstance(snapshot, dict) or "blocks" not in snapshot:
                        raise ValueError("Missing blocks in peer snapshot")
                    candidates[url] = snapshot["blocks"]
                except (httpx.HTTPError, ValueError) as error:
                    errors[url] = str(error)
        result = await run_in_threadpool(chain.adopt_best_chain, candidates)
        result["errors"].update(errors)
        if result["replaced"]:
            tip = chain.blocks[-1]
            if tip.hash == result["tip"]:
                tasks.add_task(broadcast, "/blocks", tip.to_dict())
        restored = set(result["restored_txids"])
        if restored:
            for tx in chain.pending_transactions:
                if tx.txid in restored:
                    tasks.add_task(broadcast, "/transactions", tx.to_dict())
        return result

    @app.post("/wallet")
    async def wallet():
        private, public = generate_key_pair()
        return JSONResponse({
            "address": address_from_public_key(public), "public_key": public.hex(),
            "private_key": private.private_bytes_raw().hex(),
        }, headers={"Cache-Control": "no-store"})

    @app.post("/transactions", openapi_extra=body_example({
        "type": "transfer", "sender": "00" * 32, "recipient": "11" * 32,
        "amount": 1, "fee": 0, "nonce": 0, "public_key": "00" * 32, "signature": "00" * 64,
    }))
    async def transactions(request: Request, tasks: BackgroundTasks):
        tx = Transaction.from_json(await request.body())
        txid = await run_in_threadpool(chain.add_transaction, tx)
        tasks.add_task(broadcast, "/transactions", tx.to_dict())
        return {"txid": txid}

    @app.post("/mine", openapi_extra=body_example({"recipient": "11" * 32}))
    async def mine(request: Request, tasks: BackgroundTasks):
        recipient = await string_field(request, "recipient")
        block = await run_in_threadpool(chain.mine, recipient)
        payload = block.to_dict()
        tasks.add_task(broadcast, "/blocks", payload)
        return payload

    @app.get("/chain")
    def get_chain():
        blocks = chain.blocks
        return {
            "blocks": [block.to_dict() for block in blocks], "height": blocks[-1].header.index,
            "tip": blocks[-1].hash, "total_work": chain_work(blocks),
        }

    @app.get("/headers")
    def get_headers():
        return {"headers": [block.header.to_dict() for block in chain.blocks]}

    @app.get("/blocks/{height}/proof/{txid}")
    def get_proof(height: int, txid: str):
        blocks = chain.blocks
        if not 0 <= height < len(blocks):
            raise HTTPException(404, "Unknown block")
        block = blocks[height]
        try:
            proof = merkle_proof((tx.txid for tx in block.transactions), txid)
        except ValueError as error:
            raise HTTPException(404, str(error)) from error
        return {"block_hash": block.hash, "txid": txid, "proof": proof}

    @app.get("/balance/{address}")
    def balance(address: str):
        amount, nonce = chain.account(address)
        return {"balance": amount, "next_nonce": nonce}

    @app.get("/validate")
    def validate():
        chain.validate()
        return {"valid": True, "pid": os.getpid(), "parent_pid": os.getppid()}

    @app.get("/mempool")
    def mempool():
        return {"transactions": [tx.to_dict() for tx in chain.pending_transactions]}

    @app.post("/peers", openapi_extra=body_example({"url": "http://127.0.0.1:8002"}))
    async def add_peer(request: Request):
        url = peer_url(await string_field(request, "url"))
        if url == own_url:
            raise ValueError("A node cannot add itself as a peer")
        neighbors.add(url)
        return {"peers": sorted(neighbors)}

    @app.post("/sync")
    async def sync(tasks: BackgroundTasks):
        return await synchronize(tasks)

    @app.post("/blocks", openapi_extra=body_example(GENESIS_BLOCK.to_dict()))
    async def receive_block(request: Request, tasks: BackgroundTasks):
        block = Block.from_json(await request.body())
        index = block.header.index
        try:
            await run_in_threadpool(chain.add_block, block)
        except ValueError:
            local = chain.blocks
            if index < len(local) and local[index] == block:
                return {"status": "known", "hash": block.hash}
            if block.header.previous_hash == local[-1].hash:
                raise
            block.verify()
            result = await synchronize(tasks)
            local = chain.blocks
            if index < len(local) and local[index] == block:
                return {"status": "synchronized", "hash": block.hash}
            return JSONResponse({"detail": "Block is outside the accepted chain", "sync": result},
                                status_code=409, background=tasks)
        tasks.add_task(broadcast, "/blocks", block.to_dict())
        return {"status": "accepted", "hash": block.hash}

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run one local Blockchain node")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--peer", action="append", default=[])
    args = parser.parse_args()
    uvicorn.run(create_app(args.port, args.data, args.peer), host="127.0.0.1", port=args.port,
                access_log=False)
