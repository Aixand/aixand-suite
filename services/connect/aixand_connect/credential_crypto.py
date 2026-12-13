"""Encrypt a Codex credential to the companion identity saved at pairing."""
import base64
import json
import secrets

from .protocol import ConnectError

MAX_CREDENTIAL = 64 * 1024

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
except ImportError:
    X25519PrivateKey = None


def available():
    return X25519PrivateKey is not None


def encode(value):
    return base64.b64encode(value).decode("ascii")


def decode(value, maximum):
    if not isinstance(value, str) or len(value) > ((maximum + 2) // 3) * 4:
        raise ConnectError("Invalid encrypted credential")
    raw = base64.b64decode(value, validate=True)
    if len(raw) > maximum:
        raise ConnectError("Invalid encrypted credential")
    return raw


def generate():
    return X25519PrivateKey.generate().private_bytes_raw()


def public_key(private):
    return encode(X25519PrivateKey.from_private_bytes(private).public_key().public_bytes_raw())


def valid_key(value):
    try:
        return len(decode(value, 32)) == 32
    except (TypeError, ValueError):
        return False


def cipher(private, public, nonce):
    shared = private.exchange(X25519PublicKey.from_public_bytes(decode(public, 32)))
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=nonce, info=b"aixand-connect/codex-credential-v1").derive(shared)
    return ChaCha20Poly1305(key)


def context(instance, key, lifetime):
    return json.dumps([instance, key, lifetime], separators=(",", ":")).encode()


def seal(public, data, associated):
    if not available():
        raise ConnectError("Install credential encryption support on the Suite Server")
    private = X25519PrivateKey.generate()
    nonce = secrets.token_bytes(12)
    return {"key": encode(private.public_key().public_bytes_raw()), "nonce": encode(nonce),
            "data": encode(cipher(private, public, nonce).encrypt(nonce, data, associated))}


def unseal(private, envelope, associated):
    if not available() or not isinstance(envelope, dict) or set(envelope) != {"key", "nonce", "data"}:
        raise ConnectError("Invalid encrypted credential")
    try:
        nonce = decode(envelope["nonce"], 12)
        data = decode(envelope["data"], MAX_CREDENTIAL + 16)
        private = X25519PrivateKey.from_private_bytes(private)
        return cipher(private, envelope["key"], nonce).decrypt(nonce, data, associated)
    except (ValueError, InvalidTag):
        raise ConnectError("Could not authenticate the encrypted credential") from None
