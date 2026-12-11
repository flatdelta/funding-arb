"""EIP-712 signer for Hyperliquid user-signed actions."""

from __future__ import annotations

from typing import Any

import msgpack  # type: ignore[import-untyped]
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak  # type: ignore[attr-defined]


# Constants per HL SDK. ``0x66eee`` is the SDK-hardcoded ``signatureChainId`` -
# value doesn't reflect a real chain, it's an EIP-712 domain-isolation
# parameter the server checks.
HL_SIGNATURE_CHAIN_ID = "0x66eee"
HL_VERIFYING_CONTRACT = "0x0000000000000000000000000000000000000000"
HL_DOMAIN_NAME = "HyperliquidSignTransaction"
HL_DOMAIN_VERSION = "1"


# L1 action signing uses a DIFFERENT EIP-712 domain ("Exchange", chainId=1337)
# than user-signed actions. L1 actions are signed by the AGENT wallet (the one
# authorized via ApproveAgent in HL UI), not by the master - this lets the bot
# hold a hot trading key without ever touching master funds.
HL_L1_DOMAIN_NAME = "Exchange"
HL_L1_DOMAIN_VERSION = "1"
HL_L1_CHAIN_ID = 1337


# Per-action EIP-712 type definitions (matches SDK constants verbatim).
#
# ``withdraw3``: sign with master PK to move USDC from HL spot back to an
# Arbitrum address.
WITHDRAW_SIGN_TYPES: list[dict[str, str]] = [
    {"name": "hyperliquidChain", "type": "string"},
    {"name": "destination", "type": "string"},
    {"name": "amount", "type": "string"},
    {"name": "time", "type": "uint64"},
]


# ``usdClassTransfer``: move USDC between HL spot and perp accounts. Used when
# the unified margin model needs explicit topping-up of perp from spot.
USD_CLASS_TRANSFER_SIGN_TYPES: list[dict[str, str]] = [
    {"name": "hyperliquidChain", "type": "string"},
    {"name": "amount", "type": "string"},
    {"name": "toPerp", "type": "bool"},
    {"name": "nonce", "type": "uint64"},
]


def _user_signed_payload(
    primary_type: str, payload_types: list[dict[str, str]], action: dict[str, Any]
) -> dict[str, Any]:
    """Build the EIP-712 typed-data envelope around an HL action."""
    chain_id = int(action["signatureChainId"], 16)
    return {
        "domain": {
            "name": HL_DOMAIN_NAME,
            "version": HL_DOMAIN_VERSION,
            "chainId": chain_id,
            "verifyingContract": HL_VERIFYING_CONTRACT,
        },
        "types": {
            primary_type: payload_types,
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
        },
        "primaryType": primary_type,
        "message": action,
    }


def _sign_user_signed_action(
    private_key: str,
    action: dict[str, Any],
    payload_types: list[dict[str, str]],
    primary_type: str,
    is_mainnet: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Sign a user-signed HL action with ``private_key`` and return ``(augmented_action, signature)``.
    The augmented action includes the two domain-wrapper fields HL's server reads alongside the
    payload (``signatureChainId``, ``hyperliquidChain``); both must appear in the request body or
    the server's recompute fails.
    """
    signed_action = dict(action)
    signed_action["signatureChainId"] = HL_SIGNATURE_CHAIN_ID
    signed_action["hyperliquidChain"] = "Mainnet" if is_mainnet else "Testnet"

    typed_data = _user_signed_payload(primary_type, payload_types, signed_action)
    message = encode_typed_data(full_message=typed_data)
    signed = Account.sign_message(message, private_key=private_key)
    sig: dict[str, Any] = {
        "r": "0x" + signed.r.to_bytes(32, "big").hex(),
        "s": "0x" + signed.s.to_bytes(32, "big").hex(),
        "v": signed.v,
    }
    return signed_action, sig


def sign_withdraw3(
    *,
    master_private_key: str,
    amount: str,
    destination: str,
    time_ms: int,
    is_mainnet: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Sign a ``withdraw3`` action moving ``amount`` USDC from HL to ``destination`` (an Arbitrum
    address). Returns ``(action, signature)`` ready to POST as ``{action, nonce, signature}`` body
    to ``/exchange``.
    """
    raw_action: dict[str, Any] = {
        "type": "withdraw3",
        "amount": amount,
        "destination": destination,
        "time": time_ms,
    }
    augmented_action, signature = _sign_user_signed_action(
        private_key=master_private_key,
        action=raw_action,
        payload_types=WITHDRAW_SIGN_TYPES,
        primary_type="HyperliquidTransaction:Withdraw",
        is_mainnet=is_mainnet,
    )
    return augmented_action, signature


# L1 actions (orders, cancels, modify) - signed by AGENT


def _address_to_bytes(addr: str) -> bytes:
    """Strip ``0x``, hex-decode to 20-byte address payload."""
    if not addr.startswith("0x") or len(addr) != 42:
        raise ValueError(f"invalid address: {addr!r}")
    return bytes.fromhex(addr.removeprefix("0x"))


def action_hash(
    action: dict[str, Any],
    vault_address: str | None,
    nonce: int,
    expires_after: int | None,
) -> bytes:
    """Compute the 32-byte keccak hash HL uses as L1 action identity."""
    data = msgpack.packb(action)
    data += nonce.to_bytes(8, "big")
    if vault_address is None:
        data += b"\x00"
    else:
        data += b"\x01"
        data += _address_to_bytes(vault_address)
    if expires_after is not None:
        data += b"\x00"
        data += expires_after.to_bytes(8, "big")
    return keccak(data)


def construct_phantom_agent(hash_bytes: bytes, is_mainnet: bool) -> dict[str, Any]:
    """Wrap the action hash into the "Agent" EIP-712 message HL expects."""
    return {
        "source": "a" if is_mainnet else "b",
        "connectionId": hash_bytes,
    }


def _l1_payload(phantom_agent: dict[str, Any]) -> dict[str, Any]:
    """EIP-712 envelope for L1 actions."""
    return {
        "domain": {
            "chainId": HL_L1_CHAIN_ID,
            "name": HL_L1_DOMAIN_NAME,
            "verifyingContract": HL_VERIFYING_CONTRACT,
            "version": HL_L1_DOMAIN_VERSION,
        },
        "types": {
            "Agent": [
                {"name": "source", "type": "string"},
                {"name": "connectionId", "type": "bytes32"},
            ],
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
        },
        "primaryType": "Agent",
        "message": phantom_agent,
    }


def sign_l1_action(
    *,
    agent_private_key: str,
    action: dict[str, Any],
    nonce: int,
    vault_address: str | None = None,
    expires_after: int | None = None,
    is_mainnet: bool = True,
) -> dict[str, Any]:
    """Sign an L1 trading action (order/cancel/modify/etc.) with ``agent_private_key`` and return ``{r,
    s, v}``.
    """
    hash_bytes = action_hash(action, vault_address, nonce, expires_after)
    phantom_agent = construct_phantom_agent(hash_bytes, is_mainnet)
    typed_data = _l1_payload(phantom_agent)
    message = encode_typed_data(full_message=typed_data)
    signed = Account.sign_message(message, private_key=agent_private_key)
    return {
        "r": "0x" + signed.r.to_bytes(32, "big").hex(),
        "s": "0x" + signed.s.to_bytes(32, "big").hex(),
        "v": signed.v,
    }


# User-signed actions (withdraw3, usdClassTransfer) - signed by MASTER


def sign_usd_class_transfer(
    *,
    master_private_key: str,
    amount: str,
    to_perp: bool,
    nonce: int,
    is_mainnet: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Sign a ``usdClassTransfer`` action moving ``amount`` USDC between HL spot and perp
    (``to_perp=True`` = spot->perp, False = perp->spot). Returns the same ``(action, signature)``
    shape as ``sign_withdraw3``.
    """
    raw_action: dict[str, Any] = {
        "type": "usdClassTransfer",
        "amount": amount,
        "toPerp": to_perp,
        "nonce": nonce,
    }
    augmented_action, signature = _sign_user_signed_action(
        private_key=master_private_key,
        action=raw_action,
        payload_types=USD_CLASS_TRANSFER_SIGN_TYPES,
        primary_type="HyperliquidTransaction:UsdClassTransfer",
        is_mainnet=is_mainnet,
    )
    return augmented_action, signature
