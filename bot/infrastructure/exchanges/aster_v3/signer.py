"""EIP-712 signing for Aster V3 API (Pro API with agent wallets)."""

from __future__ import annotations

import threading
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any

from eth_account import Account
from eth_account.messages import encode_typed_data


# EIP-712 domain is fixed per environment. chainId=714 on testnet, NB: chainId in
# Aster EIP-712 domain is not the EVM chain ID of the underlying network
# (Arbitrum/BSC). It's an Aster-internal namespace constant: 1666 for mainnet, 714
# for testnet.
TESTNET_CHAIN_ID = 714
MAINNET_CHAIN_ID = 1666
_DOMAIN_NAME = "AsterSignTransaction"
_DOMAIN_VERSION = "1"
_VERIFYING_CONTRACT = "0x0000000000000000000000000000000000000000"


@dataclass(frozen=True)
class AgentCredentials:
    """All three pieces of identity needed to sign a V3 request."""

    user_address: str  # main wallet (holds funds)
    signer_address: str  # agent wallet's public address
    private_key: str  # agent wallet's 32-byte private key (0x-prefixed)

    def __post_init__(self) -> None:
        # Minimal well-formedness checks so we fail fast on obvious mistakes.
        # Full signature validation happens at the first API call.
        for name, addr in (
            ("user_address", self.user_address),
            ("signer_address", self.signer_address),
        ):
            if not addr.startswith("0x") or len(addr) != 42:
                raise ValueError(
                    f"{name}={addr!r} is not a valid Ethereum address (expected 0x-prefixed, 42 chars total)"
                )
        if not self.private_key.startswith("0x") or len(self.private_key) != 66:
            raise ValueError(
                "private_key is not a valid Ethereum private key (expected 0x-prefixed, 66 chars total = 32 bytes hex)"
            )


class NonceGenerator:
    """Thread-safe monotonic nonce generator in microseconds."""

    def __init__(self) -> None:
        self._last_sec = 0
        self._counter = 0
        self._lock = threading.Lock()

    def next(self) -> int:
        """Return the next unique, monotonic nonce."""
        with self._lock:
            now_sec = int(time.time())
            if now_sec == self._last_sec:
                self._counter += 1
            else:
                self._last_sec = now_sec
                self._counter = 0
            return now_sec * 1_000_000 + self._counter


class AsterV3Signer:
    """Signs Aster V3 request payloads using EIP-712."""

    def __init__(
        self,
        credentials: AgentCredentials,
        *,
        chain_id: int,
        nonce_gen: NonceGenerator | None = None,
    ) -> None:
        self._creds = credentials
        self._chain_id = chain_id
        self._nonce_gen = nonce_gen or NonceGenerator()

    def sign(self, params: dict[str, Any]) -> dict[str, str]:
        """Add auth fields to params and return the complete signed payload."""
        # Step 1: stringify all values (Aster expects strings on the wire) and
        # drop None values. Do this before adding auth fields so the auth
        # fields get handled separately as well-known types.
        stringified: dict[str, str] = {k: str(v) for k, v in params.items() if v is not None}

        # Step 2: add auth fields. Order here doesn't matter for signing
        # because we re-serialize as query string next, but insertion order is
        # preserved in the returned dict for readability.
        stringified["nonce"] = str(self._nonce_gen.next())
        stringified["user"] = self._creds.user_address
        stringified["signer"] = self._creds.signer_address

        # Step 3: build the RAW query string for signing. "Raw" means no URL
        # encoding - Aster hashes the literal string "key=value&key=value..." and
        # the server uses the same literal representation for verification.
        raw_msg = self._raw_query_string(stringified)

        # Step 4: wrap in EIP-712 typed-data structure and sign with agent's
        # private key. The domain is fixed per environment; only the `msg`
        # field of the message payload changes per request.
        typed_data = self._build_typed_data(raw_msg)
        message = encode_typed_data(full_message=typed_data)
        signed = Account.sign_message(message, private_key=self._creds.private_key)
        stringified["signature"] = signed.signature.hex()

        return stringified

    @staticmethod
    def _raw_query_string(params: dict[str, str]) -> str:
        """Build unencoded 'key=value&key=value' string."""
        return "&".join(f"{k}={v}" for k, v in params.items())

    def _build_typed_data(self, raw_msg: str) -> dict[str, Any]:
        """Construct the EIP-712 typed-data dict that eth_account expects."""
        return {
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                    {"name": "verifyingContract", "type": "address"},
                ],
                "Message": [
                    {"name": "msg", "type": "string"},
                ],
            },
            "primaryType": "Message",
            "domain": {
                "name": _DOMAIN_NAME,
                "version": _DOMAIN_VERSION,
                "chainId": self._chain_id,
                "verifyingContract": _VERIFYING_CONTRACT,
            },
            "message": {"msg": raw_msg},
        }

    @staticmethod
    def url_encoded_query_string(signed_params: dict[str, str]) -> str:
        """Build URL-encoded query string for the actual HTTP request."""
        parts = []
        for k, v in signed_params.items():
            if k == "batchOrders":
                # Replicate the JS reference's special handling for quotes
                encoded = urllib.parse.quote(v, safe="").replace("'", "%27")
            else:
                encoded = urllib.parse.quote(v, safe="")
            parts.append(f"{k}={encoded}")
        return "&".join(parts)
