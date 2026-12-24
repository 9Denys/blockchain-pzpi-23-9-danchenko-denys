from dataclasses import replace
from hashlib import sha256
import json

import pytest

from blockchain.transaction import Transaction
from blockchain.wallet import generate_key_pair, sign_bytes


def test_transaction_rejects_a_forged_signature(transfer):
    with pytest.raises(ValueError, match="Invalid transaction signature"):
        replace(transfer, signature="00" * 64).verify()


def test_transaction_rejects_a_changed_amount(transfer):
    with pytest.raises(ValueError, match="Invalid transaction signature"):
        replace(transfer, amount=31).verify()


def test_transaction_rejects_a_valid_signature_from_a_foreign_key(transfer):
    private_key, public_key = generate_key_pair()
    changed_key = replace(transfer, public_key=public_key.hex())
    signature = sign_bytes(private_key, changed_key.signing_bytes())
    with pytest.raises(ValueError, match="Public key does not match sender"):
        replace(changed_key, signature=signature.hex()).verify()


def test_transaction_json_and_id_are_deterministic(transfer):
    payload = transfer.to_dict()
    reordered = Transaction.from_dict(dict(reversed(list(payload.items()))))
    expected = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    assert reordered.to_json() == transfer.to_json() == expected
    assert reordered.txid == transfer.txid == sha256(expected).hexdigest()
    assert json.loads(transfer.signing_bytes()) == {
        key: value for key, value in payload.items() if key != "signature"
    }


def test_transaction_round_trips_through_json(transfer):
    restored = Transaction.from_json(transfer.to_json())
    assert restored == transfer
    restored.verify()
