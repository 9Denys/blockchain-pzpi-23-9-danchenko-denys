from dataclasses import replace
from hashlib import sha256
import json

import pytest

from blockchain.transaction import Transaction
from blockchain.wallet import generate_key_pair, sign_bytes


def test_transaction_reports_parser_nesting_limit_as_invalid_json(monkeypatch):
    def reached_parser_limit(*args, **kwargs):
        raise RecursionError

    monkeypatch.setattr(json, "loads", reached_parser_limit)
    with pytest.raises(ValueError, match="JSON nesting"):
        Transaction.from_json(b"{}")


def test_transaction_verifies_a_genuine_signature(transfer):
    transfer.verify()


def test_transaction_rejects_a_forged_signature(transfer):
    with pytest.raises(ValueError, match="Invalid transaction signature"):
        replace(transfer, signature="00" * 64).verify()


@pytest.mark.parametrize("updates", [{"amount": 31}, {"fee": 3}, {"nonce": 1}])
def test_transaction_rejects_changes_to_signed_fields(transfer, updates):
    with pytest.raises(ValueError, match="Invalid transaction signature"):
        replace(transfer, **updates).verify()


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


def test_transaction_rejects_duplicate_json_fields(transfer):
    data = b'{"amount":30,' + transfer.to_json()[1:]
    with pytest.raises(ValueError, match="duplicate fields"):
        Transaction.from_json(data)


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    [
        ("amount", 0),
        ("amount", -1),
        ("amount", True),
        ("amount", 30.0),
        ("amount", "30"),
        ("fee", -1),
        ("fee", False),
        ("fee", 2.0),
        ("nonce", -1),
        ("nonce", False),
        ("nonce", 0.0),
        ("sender", "invalid"),
        ("recipient", "AA" * 32),
        ("public_key", "xx" * 32),
        ("signature", "00" * 63),
        ("type", "coinbase"),
    ],
)
def test_transaction_rejects_invalid_fields(transfer, field, invalid_value):
    with pytest.raises(ValueError, match=field):
        Transaction.from_dict({**transfer.to_dict(), field: invalid_value})


def test_transaction_rejects_fields_outside_its_schema(transfer):
    with pytest.raises(ValueError, match="required fields"):
        Transaction.from_dict({**transfer.to_dict(), "extra": 0})
