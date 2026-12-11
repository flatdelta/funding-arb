"""Tests for the Hyperliquid EIP-712 signer (withdraw3 + usdClassTransfer)."""

from __future__ import annotations

from eth_account import Account
from eth_account.messages import encode_typed_data

from bot.infrastructure.exchanges.hyperliquid.signer import (
    HL_DOMAIN_NAME,
    HL_DOMAIN_VERSION,
    HL_L1_CHAIN_ID,
    HL_L1_DOMAIN_NAME,
    HL_SIGNATURE_CHAIN_ID,
    HL_VERIFYING_CONTRACT,
    USD_CLASS_TRANSFER_SIGN_TYPES,
    WITHDRAW_SIGN_TYPES,
    _l1_payload,
    _user_signed_payload,
    action_hash,
    construct_phantom_agent,
    sign_l1_action,
    sign_usd_class_transfer,
    sign_withdraw3,
)


# Deterministic test key - its derived address is what the signature should
# recover to.
_TEST_PK = "0x" + "ab" * 32  # pragma: allowlist secret
_TEST_ADDR = "0xe239cdc5fbe977a8a141B72194D3CF8c41bC5BC6"


# Constants pinned (SDK parity)


def test_signature_chain_id_is_sdk_hardcoded_value() -> None:
    """HL SDK uses ``0x66eee`` regardless of mainnet/testnet - it's an EIP-712 domain-isolation
    parameter, not a real chain id.
    """
    assert HL_SIGNATURE_CHAIN_ID == "0x66eee"


def test_domain_constants_match_sdk() -> None:
    """``name``, ``version``, and ``verifyingContract`` are constants in the HL EIP-712 domain;
    mismatched ones rebuild a different domain separator and the server rejects.
    """
    assert HL_DOMAIN_NAME == "HyperliquidSignTransaction"
    assert HL_DOMAIN_VERSION == "1"
    assert HL_VERIFYING_CONTRACT == "0x0000000000000000000000000000000000000000"


def test_withdraw_sign_types_order() -> None:
    """Order matters in EIP-712 encodeType - recomputing with shuffled field order produces a different
    typeHash.
    """
    assert [t["name"] for t in WITHDRAW_SIGN_TYPES] == [
        "hyperliquidChain",
        "destination",
        "amount",
        "time",
    ]
    assert [t["type"] for t in WITHDRAW_SIGN_TYPES] == ["string", "string", "string", "uint64"]


def test_usd_class_transfer_sign_types_order() -> None:
    assert [t["name"] for t in USD_CLASS_TRANSFER_SIGN_TYPES] == [
        "hyperliquidChain",
        "amount",
        "toPerp",
        "nonce",
    ]
    assert [t["type"] for t in USD_CLASS_TRANSFER_SIGN_TYPES] == ["string", "string", "bool", "uint64"]


# Sign + recover (end-to-end crypto check)


def _recover_from_signed(action: dict, sig: dict, primary_type: str, types: list) -> str:
    """Helper: rebuild EIP-712 message + signature hex, recover signer."""
    typed = _user_signed_payload(primary_type, types, action)
    message = encode_typed_data(full_message=typed)
    sig_hex = sig["r"] + sig["s"][2:] + format(sig["v"], "02x")
    return Account.recover_message(message, signature=sig_hex)


def test_withdraw3_signature_recovers_to_master() -> None:
    """End-to-end: the sig over an augmented withdraw3 action recovers to the address derived from the
    signing PK.
    """
    action, sig = sign_withdraw3(
        master_private_key=_TEST_PK,
        amount="5.0",
        destination="0xdEAd00000000000000000000000000000000DEad",
        time_ms=1779890000000,
    )
    recovered = _recover_from_signed(action, sig, "HyperliquidTransaction:Withdraw", WITHDRAW_SIGN_TYPES)
    assert recovered.lower() == _TEST_ADDR.lower()


def test_usd_class_transfer_signature_recovers_to_master() -> None:
    action, sig = sign_usd_class_transfer(
        master_private_key=_TEST_PK,
        amount="10.0",
        to_perp=True,
        nonce=1779890000001,
    )
    recovered = _recover_from_signed(
        action, sig, "HyperliquidTransaction:UsdClassTransfer", USD_CLASS_TRANSFER_SIGN_TYPES
    )
    assert recovered.lower() == _TEST_ADDR.lower()


def test_augmented_action_contains_domain_wrappers() -> None:
    """Returned action MUST carry both ``signatureChainId`` and ``hyperliquidChain`` - the HL server
    reads them from the action body alongside the payload fields, not from a separate header.
    """
    action, _ = sign_withdraw3(
        master_private_key=_TEST_PK,
        amount="5.0",
        destination=_TEST_ADDR,
        time_ms=1,
    )
    assert action["signatureChainId"] == HL_SIGNATURE_CHAIN_ID
    assert action["hyperliquidChain"] == "Mainnet"


def test_testnet_flag_swaps_hyperliquid_chain() -> None:
    """``is_mainnet=False`` flips ``hyperliquidChain`` to ``Testnet`` so the same signed action can't
    replay across environments.
    """
    action, _ = sign_withdraw3(
        master_private_key=_TEST_PK,
        amount="5.0",
        destination=_TEST_ADDR,
        time_ms=1,
        is_mainnet=False,
    )
    assert action["hyperliquidChain"] == "Testnet"


def test_signature_v_is_recovery_id_27_or_28() -> None:
    """``v`` is the 1-byte recovery id appended to compact sigs."""
    _, sig = sign_withdraw3(
        master_private_key=_TEST_PK,
        amount="5.0",
        destination=_TEST_ADDR,
        time_ms=1,
    )
    assert sig["v"] in (27, 28)


def test_signature_components_are_32_byte_hex() -> None:
    _, sig = sign_withdraw3(
        master_private_key=_TEST_PK,
        amount="5.0",
        destination=_TEST_ADDR,
        time_ms=1,
    )
    # 0x prefix + 64 hex chars = 32 bytes each
    assert sig["r"].startswith("0x") and len(sig["r"]) == 66
    assert sig["s"].startswith("0x") and len(sig["s"]) == 66


def test_signature_changes_when_destination_changes() -> None:
    """Sanity: identical inputs except destination -> different sig."""
    _, sig_a = sign_withdraw3(
        master_private_key=_TEST_PK,
        amount="5.0",
        destination="0xaa" * 20,
        time_ms=1,
    )
    _, sig_b = sign_withdraw3(
        master_private_key=_TEST_PK,
        amount="5.0",
        destination="0xbb" * 20,
        time_ms=1,
    )
    assert sig_a["r"] != sig_b["r"] or sig_a["s"] != sig_b["s"]


# L1 action signing (orders / cancels)


def test_l1_domain_constants_match_sdk() -> None:
    """L1 actions use a DIFFERENT EIP-712 domain than user-signed actions: name=Exchange, chainId=1337."""
    assert HL_L1_DOMAIN_NAME == "Exchange"
    assert HL_L1_CHAIN_ID == 1337


def test_action_hash_is_deterministic() -> None:
    """msgpack-pack + nonce + None-flags + keccak = stable for fixed input."""
    action = {"type": "order", "orders": [{"a": 0, "b": True, "p": "1", "s": "1", "r": False, "t": {}}]}
    h1 = action_hash(action, None, 12345, None)
    h2 = action_hash(action, None, 12345, None)
    assert h1 == h2
    assert isinstance(h1, bytes) and len(h1) == 32


def test_action_hash_differs_for_different_nonces() -> None:
    """Replay protection - same action, different nonce -> different hash, hence different sig."""
    action = {"type": "order"}
    assert action_hash(action, None, 1, None) != action_hash(action, None, 2, None)


def test_action_hash_differs_when_vault_address_set() -> None:
    """vault_address=None encodes as 0x00 byte; setting it appends a different prefix + 20-byte addr."""
    action = {"type": "order"}
    h_none = action_hash(action, None, 1, None)
    h_vault = action_hash(action, "0x" + "ab" * 20, 1, None)
    assert h_none != h_vault


def test_action_hash_rejects_malformed_vault_address() -> None:
    """Bad vault address -> loud ValueError before hashing."""
    import pytest as _pytest

    with _pytest.raises(ValueError, match="invalid address"):
        action_hash({"type": "order"}, "not-an-address", 1, None)


def test_action_hash_differs_when_expires_after_set() -> None:
    """expires_after=None skips the suffix entirely; setting it appends 0x00 + uint64-BE."""
    action = {"type": "order"}
    h_none = action_hash(action, None, 1, None)
    h_exp = action_hash(action, None, 1, expires_after=999)
    assert h_none != h_exp


def test_phantom_agent_source_flips_on_testnet() -> None:
    """Source = "a" mainnet, "b" testnet - different sig on different envs even with identical
    action+nonce.
    """
    h = b"\x00" * 32
    assert construct_phantom_agent(h, is_mainnet=True)["source"] == "a"
    assert construct_phantom_agent(h, is_mainnet=False)["source"] == "b"


def test_sign_l1_action_recovers_to_agent() -> None:
    """End-to-end: an order signed with the agent PK must recover to the agent's address via the L1
    payload's EIP-712 envelope.
    """
    action = {
        "type": "order",
        "orders": [{"a": 0, "b": True, "p": "1.0", "s": "0.001", "r": False, "t": {"limit": {"tif": "Gtc"}}}],
        "grouping": "na",
    }
    nonce = 1779890000000
    sig = sign_l1_action(agent_private_key=_TEST_PK, action=action, nonce=nonce)

    h = action_hash(action, None, nonce, None)
    typed = _l1_payload(construct_phantom_agent(h, is_mainnet=True))
    message = encode_typed_data(full_message=typed)
    sig_hex = sig["r"] + sig["s"][2:] + format(sig["v"], "02x")
    recovered = Account.recover_message(message, signature=sig_hex)
    assert recovered.lower() == _TEST_ADDR.lower()


def test_l1_payload_uses_bytes32_for_connection_id() -> None:
    """``connectionId`` is the raw 32-byte action hash - must declare type=bytes32 (not string / bytes
    / address) so eth_account encodes the 32 bytes verbatim, matching HL's server.
    """
    typed = _l1_payload({"source": "a", "connectionId": b"\x00" * 32})
    agent_types = typed["types"]["Agent"]
    conn_type = next(t["type"] for t in agent_types if t["name"] == "connectionId")
    assert conn_type == "bytes32"


# Cross-vector regression pin: namixai/signer golden vector
# Independent EIP-712 implementation (github.com/namixai/signer, Rust
# Nitro-enclave signer) whose HL output is cross-checked byte-for-byte against
# the official hyperliquid-python-sdk.
_GOLDEN_HL_PK = "0x29fb5198ba9dfd7419723d2cf6dae53c46d7df83bd89dfb20419249432f83209"  # pragma: allowlist secret


def test_l1_order_matches_namixai_golden_vector() -> None:
    import msgpack

    action = {
        "type": "order",
        "orders": [{"a": 0, "b": True, "p": "50000", "s": "0.001", "r": False, "t": {"limit": {"tif": "Gtc"}}}],
        "grouping": "na",
    }
    nonce = 1700000000000

    assert msgpack.packb(action).hex() == (
        "83a474797065a56f72646572a66f72646572739186a16100a162c3a170a5"
        "3530303030a173a5302e303031a172c2a17481a56c696d697481a3746966"
        "a3477463a867726f7570696e67a26e61"
    )
    assert action_hash(action, None, nonce, None).hex() == (
        "323b547050d98eb76afbf8d096d1c5340512df18a3e4179990a666cc32fba0ce"
    )
    sig = sign_l1_action(agent_private_key=_GOLDEN_HL_PK, action=action, nonce=nonce, is_mainnet=True)
    assert sig["r"] == "0x348ff44b3c53aac13989f298e0cb66050522a841a51629b027b86aa83fa964f0"
    assert sig["s"] == "0x4e69694254a8e68f47a0d7854370d596aba2c88742cf478cc1e0e34389dbca29"
    assert sig["v"] == 27
