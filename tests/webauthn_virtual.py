"""ES256 software authenticator for passkey service tests. No browser."""

from __future__ import annotations

import hashlib
import json
import secrets

import cbor2
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.hashes import SHA256
from webauthn.helpers import bytes_to_base64url, encode_cbor

_UP = 0x01
_UV = 0x04
_BE = 0x08
_BS = 0x10
_AT = 0x40


class VirtualPasskey:
    def __init__(self, *, rp_id: str, origin: str, backup: bool = True) -> None:
        self.rp_id = rp_id
        self.origin = origin
        self.backup = backup
        private = ec.generate_private_key(ec.SECP256R1())
        self._private = private
        numbers = private.public_key().public_numbers()
        self._x = numbers.x.to_bytes(32, "big")
        self._y = numbers.y.to_bytes(32, "big")
        self.credential_id = secrets.token_bytes(32)
        self.aaguid = bytes.fromhex("0102030405060708090a0b0c0d0e0f10")
        self.sign_count = 0

    def create(self, options, *, uv: bool = True) -> dict:
        self.sign_count = 0
        auth_data = self._auth_data(options.rp.id or self.rp_id, 0, attested=True, uv=uv)
        client_data = self._client_data("webauthn.create", options.challenge, self.origin)
        body = {
            "id": bytes_to_base64url(self.credential_id),
            "rawId": bytes_to_base64url(self.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": bytes_to_base64url(client_data),
                "attestationObject": bytes_to_base64url(
                    cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
                ),
                "transports": ["internal"],
            },
        }
        return body

    def get(
        self,
        options,
        *,
        user_handle: bytes | None,
        sign_count: int | None = None,
        origin: str | None = None,
        uv: bool = True,
    ) -> dict:
        if sign_count is None:
            self.sign_count += 1
            used = self.sign_count
        else:
            used = sign_count
            self.sign_count = sign_count
        rp_id = options.rp_id or self.rp_id
        auth_data = self._auth_data(rp_id, used, attested=False, uv=uv)
        client_data = self._client_data("webauthn.get", options.challenge, origin or self.origin)
        signature = self._private.sign(
            auth_data + hashlib.sha256(client_data).digest(),
            ec.ECDSA(SHA256()),
        )
        response = {
            "clientDataJSON": bytes_to_base64url(client_data),
            "authenticatorData": bytes_to_base64url(auth_data),
            "signature": bytes_to_base64url(signature),
        }
        if user_handle is not None:
            response["userHandle"] = bytes_to_base64url(user_handle)
        return {
            "id": bytes_to_base64url(self.credential_id),
            "rawId": bytes_to_base64url(self.credential_id),
            "type": "public-key",
            "response": response,
        }

    def _auth_data(self, rp_id: str, sign_count: int, *, attested: bool, uv: bool) -> bytes:
        flags = _UP
        if uv:
            flags |= _UV
        if self.backup:
            flags |= _BE | _BS
        if attested:
            flags |= _AT
        body = hashlib.sha256(rp_id.encode("utf-8")).digest()
        body += bytes([flags]) + sign_count.to_bytes(4, "big")
        if not attested:
            return body
        cose = encode_cbor({1: 2, 3: -7, -1: 1, -2: self._x, -3: self._y})
        return (
            body
            + self.aaguid
            + len(self.credential_id).to_bytes(2, "big")
            + self.credential_id
            + cose
        )

    def _client_data(self, kind: str, challenge: bytes, origin: str) -> bytes:
        payload = {
            "type": kind,
            "challenge": bytes_to_base64url(challenge),
            "origin": origin,
        }
        return json.dumps(payload, separators=(",", ":")).encode("utf-8")
