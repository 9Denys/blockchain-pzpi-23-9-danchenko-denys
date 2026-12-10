from hashlib import sha256

from blockchain.wallet import address_from_public_key, generate_key_pair, public_key_bytes, sign_bytes, verify_signature


def test_wallet_generates_key_pair_and_hash_address():
    private_key, public_key = generate_key_pair()
    assert public_key_bytes(private_key) == public_key
    assert len(public_key) == 32
    assert address_from_public_key(public_key) == sha256(public_key).hexdigest()


def test_wallet_verifies_signature_for_the_original_bytes():
    private_key, public_key = generate_key_pair()
    data = b"signed message"
    signature = sign_bytes(private_key, data)
    assert len(signature) == 64
    assert verify_signature(public_key, data, signature)
    assert not verify_signature(public_key, data + b"!", signature)
