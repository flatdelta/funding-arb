"""Unit tests for AsterV3Signer."""

from __future__ import annotations

import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data

from bot.infrastructure.exchanges.aster_v3.signer import (
    TESTNET_CHAIN_ID,
    AgentCredentials,
    AsterV3Signer,
    NonceGenerator,
)


# Test credentials: the well-known public Hardhat/Anvil development account #0
# as the agent, and a placeholder user address.
_TEST_USER = "0xF501D63AF42Ac9527A3a476eF3ede344C020bA3C"
_TEST_SIGNER = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
_TEST_PRIV = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"  # pragma: allowlist secret


@pytest.fixture
def creds() -> AgentCredentials:
    return AgentCredentials(
        user_address=_TEST_USER,
        signer_address=_TEST_SIGNER,
        private_key=_TEST_PRIV,
    )


@pytest.fixture
def signer(creds: AgentCredentials) -> AsterV3Signer:
    return AsterV3Signer(creds, chain_id=TESTNET_CHAIN_ID)


# Credential validation


class TestAgentCredentials:
    def test_valid_construction(self) -> None:
        creds = AgentCredentials(
            user_address=_TEST_USER,
            signer_address=_TEST_SIGNER,
            private_key=_TEST_PRIV,
        )
        assert creds.user_address == _TEST_USER

    def test_rejects_non_hex_address(self) -> None:
        with pytest.raises(ValueError, match="not a valid Ethereum address"):
            AgentCredentials(
                user_address="not-an-address",
                signer_address=_TEST_SIGNER,
                private_key=_TEST_PRIV,
            )

    def test_rejects_short_address(self) -> None:
        with pytest.raises(ValueError, match="not a valid Ethereum address"):
            AgentCredentials(
                user_address="0x1234",  # too short
                signer_address=_TEST_SIGNER,
                private_key=_TEST_PRIV,
            )

    def test_rejects_bad_private_key(self) -> None:
        with pytest.raises(ValueError, match="not a valid Ethereum private key"):
            AgentCredentials(
                user_address=_TEST_USER,
                signer_address=_TEST_SIGNER,
                private_key="0xdeadbeef",  # too short  # pragma: allowlist secret
            )


# NonceGenerator


class TestNonceGenerator:
    def test_nonces_are_monotonic(self) -> None:
        gen = NonceGenerator()
        nonces = [gen.next() for _ in range(100)]
        assert nonces == sorted(nonces)
        assert len(set(nonces)) == 100  # all unique

    def test_nonces_are_microsecond_scale(self) -> None:
        """Nonce should be ~ current microsecond timestamp."""
        import time

        gen = NonceGenerator()
        before = int(time.time() * 1_000_000)
        nonce = gen.next()
        after = int(time.time() * 1_000_000)
        # Allow some drift - monotonic but within 1 second
        assert before - 1_000_000 <= nonce <= after + 1_000_000


# Signing - the heart of the test suite


class TestAsterV3Signer:
    def test_signed_payload_has_required_fields(self, signer: AsterV3Signer) -> None:
        signed = signer.sign({"symbol": "BTCUSDT", "side": "BUY"})
        assert "user" in signed
        assert "signer" in signed
        assert "nonce" in signed
        assert "signature" in signed
        assert signed["symbol"] == "BTCUSDT"
        assert signed["side"] == "BUY"

    def test_signature_recovers_to_signer_address(self, signer: AsterV3Signer) -> None:
        """The crypto proof."""
        signed = signer.sign({"symbol": "BTCUSDT", "side": "BUY", "quantity": "0.01"})

        # Recreate the exact typed data that was signed
        raw_params = {k: v for k, v in signed.items() if k != "signature"}
        raw_msg = "&".join(f"{k}={v}" for k, v in raw_params.items())
        typed_data = signer._build_typed_data(raw_msg)

        # Recover signing address from the signature
        message = encode_typed_data(full_message=typed_data)
        recovered = Account.recover_message(message, signature=signed["signature"])

        # Must match the agent wallet's public address (case-insensitive -
        # Ethereum addresses are hex, checksummed forms differ only in case)
        assert recovered.lower() == _TEST_SIGNER.lower()

    def test_different_params_produce_different_signatures(self, signer: AsterV3Signer) -> None:
        a = signer.sign({"symbol": "BTCUSDT", "side": "BUY"})
        b = signer.sign({"symbol": "BTCUSDT", "side": "SELL"})
        assert a["signature"] != b["signature"]

    def test_nonce_increments_across_calls(self, signer: AsterV3Signer) -> None:
        a = signer.sign({"symbol": "BTCUSDT"})
        b = signer.sign({"symbol": "BTCUSDT"})
        assert int(b["nonce"]) > int(a["nonce"])

    def test_none_values_are_dropped(self, signer: AsterV3Signer) -> None:
        signed = signer.sign({"symbol": "BTCUSDT", "stopPrice": None})
        assert "stopPrice" not in signed
        assert "symbol" in signed

    def test_url_encoding_escapes_specials(self) -> None:
        signed = {
            "batchOrders": "[{'symbol':'BTCUSDT','side':'BUY'}]",
            "signature": "0xabc",
        }
        encoded = AsterV3Signer.url_encoded_query_string(signed)
        # Single quotes become %27 per Aster batchOrders spec
        assert "%27" in encoded
        # Other keys encoded normally
        assert "signature=0xabc" in encoded


# Integration with known-good test vectors
# The demo.py in aster-code-demo gives us known input->output pairs (sort of).


# Cross-vector regression pin: namixai/signer golden vector
# Independent EIP-712 implementation (github.com/namixai/signer) whose Aster
# output is cross-checked against eth_account.
def test_matches_namixai_golden_vector() -> None:
    from bot.infrastructure.exchanges.aster_v3.signer import MAINNET_CHAIN_ID

    pk = "0x" + "11" * 32  # pragma: allowlist secret
    creds = AgentCredentials(
        user_address="0x" + "11" * 20,
        signer_address="0x" + "22" * 20,
        private_key=pk,
    )
    signer = AsterV3Signer(creds, chain_id=MAINNET_CHAIN_ID)
    msg = (
        "nonce=1715610000000000"
        "&signer=0xd1d6e1efb53cad17f1cf21a01b76b3ad81b2c4c2"
        "&symbol=ASTERUSDT&side=BUY&type=LIMIT&quantity=20&price=0.5"
    )
    typed = signer._build_typed_data(msg)
    message = encode_typed_data(full_message=typed)
    signed = Account.sign_message(message, private_key=pk)
    sig = signed.signature.hex()
    sig = sig if sig.startswith("0x") else "0x" + sig
    assert sig == (
        "0x55ed23a055281699127a9eaf4cd7f434e554d3b43ea0005bb9148a90b0c77df2"
        "5d652dcd2ee8d37f90ea3838fff681e30e0ed812698327e2449b6915edb2c8471c"
    )
