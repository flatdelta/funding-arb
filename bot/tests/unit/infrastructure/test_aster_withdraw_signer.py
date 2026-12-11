"""Tests for AsterV3WithdrawSigner - the EIP-712 signer for user-withdraw."""

from __future__ import annotations

import time

import pytest

from bot.infrastructure.exchanges.aster_v3.signer import AgentCredentials
from bot.infrastructure.exchanges.aster_v3.withdraw_signer import (
    CHAIN_NAMES,
    AsterV3WithdrawSigner,
    WithdrawNonceGenerator,
    build_withdraw_typed_data,
    chain_name_for,
    format_float_str,
)


# Deterministic test creds - not real funds.
TEST_CREDS = AgentCredentials(
    user_address="0xe239cdc5fbe977a8a141B72194D3CF8c41bC5BC6",
    signer_address="0xe239cdc5fbe977a8a141B72194D3CF8c41bC5BC6",
    private_key="0x" + "ab" * 32,  # pragma: allowlist secret
)


# chain name mapping


# format_float_str - pinning aster's truncate-then-pad invariant
# These tests exist to PREVENT well-meaning refactors.


@pytest.mark.parametrize(
    ("value", "scale", "expected"),
    [
        # Pad to exact scale (the #1 bug that broke our V3 flow)
        ("1", 2, "1.00"),
        ("1.0", 2, "1.00"),
        ("1.00", 2, "1.00"),
        (1, 2, "1.00"),
        (1.0, 2, "1.00"),
        # Already-at-scale values pass through
        ("9.47", 2, "9.47"),
        ("0.51", 2, "0.51"),
        # Truncate, not round-half-even (banker's rounding is wrong)
        ("1.405", 2, "1.40"),  # not "1.40" via round-half - same here but check name
        ("0.999", 2, "0.99"),  # not "1.00" via round-up
        ("9.998", 2, "9.99"),  # not "10.00" via round-up
        ("1.499", 2, "1.49"),  # not "1.50" via round-half
        # Whole values + zero
        ("100", 2, "100.00"),
        ("0", 2, "0.00"),
        ("0.0", 2, "0.00"),
        # Other scales (for future per-asset support)
        ("1.234567", 6, "1.234567"),
        ("1.9999999", 6, "1.999999"),
        ("1", 6, "1.000000"),
    ],
)
def test_format_float_str_truncate_pad(value: object, scale: int, expected: str) -> None:
    """Aster server expects truncate-then-pad to ``scale`` digits."""
    assert format_float_str(value, scale) == expected  # type: ignore[arg-type]


def test_format_float_str_uses_truncation_not_rounding() -> None:
    """Explicit anti-rounding pin: same value, different scales - must always cut digits, never round
    up.
    """
    assert format_float_str("1.999", 2) == "1.99"
    assert format_float_str("1.999", 1) == "1.9"
    assert format_float_str("1.999", 0) == "1"


def test_chain_names_cover_supported_evm() -> None:
    # V3 sapi user-withdraw expects the long names ("Arbitrum", "Ethereum") in
    # the EIP-712 ``destination Chain`` field.
    assert CHAIN_NAMES[1] == "Ethereum"
    assert CHAIN_NAMES[56] == "BSC"
    assert CHAIN_NAMES[42161] == "Arbitrum"


def test_chain_name_for_unsupported_raises() -> None:
    # Tron-101 is supported by aster for SOL withdrawals (different endpoint)
    # but not in our EVM map.
    with pytest.raises(ValueError, match="unsupported aster withdrawal chainId=137"):
        chain_name_for(137)


# typed-data shape


def test_typed_data_domain_uses_target_chain_id_not_aster_internal() -> None:
    """Withdraw domain.chainId is the EVM chain (56, 42161, ...), not the trading-domain's
    aster-internal 1666.
    """
    td = build_withdraw_typed_data(
        chain_id=56,
        destination="0xreceiver",
        asset="USDT",
        amount="5.0",
        fee="0.1",
        nonce=1234,
    )
    assert td["domain"]["chainId"] == 56
    assert td["domain"]["name"] == "Aster"
    assert td["domain"]["version"] == "1"
    assert td["domain"]["verifyingContract"] == "0x0000000000000000000000000000000000000000"


def test_typed_data_message_fields_match_spec() -> None:
    td = build_withdraw_typed_data(
        chain_id=42161,
        destination="0xreceiver",
        asset="USDT",
        amount="5.0",
        fee="0.1",
        nonce=999,
        aster_chain="Mainnet",
    )
    msg = td["message"]
    # Aster's spec is literal about field names - including the ones that
    # contain spaces.
    assert msg == {
        "type": "Withdraw",
        "destination": "0xreceiver",
        "destination Chain": "Arbitrum",
        "token": "USDT",
        "amount": "5.0",
        "fee": "0.1",
        "nonce": 999,
        "aster chain": "Mainnet",
    }


def test_typed_data_type_names_in_action_list() -> None:
    td = build_withdraw_typed_data(
        chain_id=56,
        destination="0x1234567890123456789012345678901234567890",
        asset="X",
        amount="1",
        fee="0",
        nonce=1,
    )
    action_fields = [f["name"] for f in td["types"]["Action"]]
    # The "Action" type list - order doesn't matter for EIP-712, but the names
    # with spaces must round-trip identically to the message keys.
    assert "destination Chain" in action_fields
    assert "aster chain" in action_fields


# nonce generator


def test_nonce_generator_monotonic() -> None:
    """Sequential calls within a second must produce strictly increasing values so aster's per-user
    uniqueness check doesn't reject bursts.
    """
    gen = WithdrawNonceGenerator()
    values = [gen.next() for _ in range(100)]
    assert values == sorted(set(values))


def test_nonce_generator_resembles_microseconds_magnitude() -> None:
    """Withdraw EIP-712 nonce is us (16 digits) per docs literal example
    ``userNonce=1761210000000000``.
    """
    gen = WithdrawNonceGenerator()
    v = gen.next()
    now_us = int(time.time()) * 1_000_000
    assert now_us - 10_000_000 <= v <= now_us + 10_000_000


# end-to-end sign


def test_signer_returns_user_nonce_and_signature_strings() -> None:
    signer = AsterV3WithdrawSigner(TEST_CREDS)
    nonce, sig = signer.sign(
        chain_id=56,
        destination="0x1234567890123456789012345678901234567890",
        asset="USDT",
        amount="5.0",
        fee="0.1",
    )
    # Nonce is a stringified integer; signature is hex (65 bytes) with the 0x
    # prefix that aster's user-withdraw endpoint requires.
    assert nonce.isdigit()
    assert sig.startswith("0x")
    assert len(sig) == 132  # "0x" + 130 hex chars (65 bytes)
    int(sig, 16)  # valid hex


def test_signature_is_deterministic_when_nonce_fixed() -> None:
    """Wiring sanity: same inputs (same nonce, same key, same message) must produce the same signature
    byte-for-byte.
    """

    class _FixedNonce:
        def __init__(self, value: int) -> None:
            self._value = value

        def next(self) -> int:
            return self._value

    signer_a = AsterV3WithdrawSigner(TEST_CREDS, nonce_gen=_FixedNonce(42))  # type: ignore[arg-type]
    signer_b = AsterV3WithdrawSigner(TEST_CREDS, nonce_gen=_FixedNonce(42))  # type: ignore[arg-type]
    _, sig_a = signer_a.sign(
        chain_id=56, destination="0x1234567890123456789012345678901234567890", asset="USDT", amount="1", fee="0"
    )
    _, sig_b = signer_b.sign(
        chain_id=56, destination="0x1234567890123456789012345678901234567890", asset="USDT", amount="1", fee="0"
    )
    assert sig_a == sig_b


def test_sign_raises_when_pk_doesnt_match_user_address() -> None:
    """Recovery verification: if the configured ``user_address`` doesn't match the address derived from
    ``private_key``, ``sign()`` raises before returning the sig.
    """
    mismatch_creds = AgentCredentials(
        # PK derives to a specific address (sha256("test")[:32] private key);
        # user_address is deliberately a different address.
        user_address="0x1111111111111111111111111111111111111111",
        signer_address="0x1111111111111111111111111111111111111111",
        private_key="0x" + "ab" * 32,  # pragma: allowlist secret - derives to 0xe2399...
    )
    signer = AsterV3WithdrawSigner(mismatch_creds)
    with pytest.raises(RuntimeError, match="keystore mismatch"):
        signer.sign(
            chain_id=42161,
            destination="0xdEAd00000000000000000000000000000000DEad",
            asset="USDT",
            amount="1.00",
            fee="0.51",
        )


def test_sign_with_nonce_also_verifies_recovery() -> None:
    """The single-nonce variant must apply the same recovery check."""
    mismatch_creds = AgentCredentials(
        user_address="0x1111111111111111111111111111111111111111",
        signer_address="0x1111111111111111111111111111111111111111",
        private_key="0x" + "ab" * 32,  # pragma: allowlist secret
    )
    signer = AsterV3WithdrawSigner(mismatch_creds)
    with pytest.raises(RuntimeError, match="keystore mismatch"):
        signer.sign_with_nonce(
            chain_id=42161,
            destination="0xdEAd00000000000000000000000000000000DEad",
            asset="USDT",
            amount="1.00",
            fee="0.51",
            nonce=12345,
        )


def test_sign_with_nonce_returns_prefixed_hex_on_valid_creds() -> None:
    """Happy-path coverage for ``sign_with_nonce`` (deterministic key whose address matches
    TEST_CREDS.user_address - recovery check passes).
    """
    signer = AsterV3WithdrawSigner(TEST_CREDS)
    sig = signer.sign_with_nonce(
        chain_id=42161,
        destination="0xdEAd00000000000000000000000000000000DEad",
        asset="USDT",
        amount="1.00",
        fee="0.51",
        nonce=12345,
    )
    assert sig.startswith("0x")
    assert len(sig) == 132  # "0x" + 65 bytes hex
    int(sig, 16)  # valid hex


def test_different_chain_id_produces_different_signature() -> None:
    """Domain separation: same business inputs on different target chains MUST sign to different
    signatures (EIP-712 includes chainId in the domain hash).
    """

    class _FixedNonce:
        def next(self) -> int:
            return 100

    signer = AsterV3WithdrawSigner(TEST_CREDS, nonce_gen=_FixedNonce())  # type: ignore[arg-type]
    _, sig_bsc = signer.sign(
        chain_id=56, destination="0x1234567890123456789012345678901234567890", asset="USDT", amount="1", fee="0"
    )

    signer2 = AsterV3WithdrawSigner(TEST_CREDS, nonce_gen=_FixedNonce())  # type: ignore[arg-type]
    _, sig_arb = signer2.sign(
        chain_id=42161, destination="0x1234567890123456789012345678901234567890", asset="USDT", amount="1", fee="0"
    )

    assert sig_bsc != sig_arb
