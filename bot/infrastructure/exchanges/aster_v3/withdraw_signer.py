"""EIP-712 signer for Aster V3 user-withdraw action."""

from __future__ import annotations

import threading
import time
from decimal import ROUND_DOWN, Decimal
from typing import Any

from eth_account import Account
from eth_account.messages import encode_typed_data

from bot.infrastructure.exchanges.aster_v3.signer import AgentCredentials


def format_float_str(value: Decimal | str | int | float, scale: int) -> str:
    """Mirror aster server's on-chain ``numberToFloatStrHash`` canonical form."""
    d = value if isinstance(value, Decimal) else Decimal(str(value))
    q = d.quantize(Decimal(10) ** -scale, rounding=ROUND_DOWN)
    return f"{q:.{scale}f}"


# Domain constants per aster's EVM withdrawal spec. Distinct from the trading
# V3 domain.
_WITHDRAW_DOMAIN_NAME = "Aster"
_WITHDRAW_DOMAIN_VERSION = "1"
_WITHDRAW_VERIFYING_CONTRACT = "0x0000000000000000000000000000000000000000"


# EVM chainId -> human chain name that appears in the message body's
# ``destination Chain`` field. Aster's server matches this string literally;
# mismatched casing/abbreviation rejects the signature.
CHAIN_NAMES: dict[int, str] = {
    1: "Ethereum",
    56: "BSC",
    42161: "Arbitrum",
}


def chain_name_for(chain_id: int) -> str:
    """Map an EVM chainId to the human chain-name aster expects."""
    name = CHAIN_NAMES.get(chain_id)
    if name is None:
        raise ValueError(f"unsupported aster withdrawal chainId={chain_id}; supported: {sorted(CHAIN_NAMES)}")
    return name


class WithdrawNonceGenerator:
    """Microsecond-magnitude nonce for the withdraw EIP-712 action."""

    def __init__(self) -> None:
        self._last_sec = 0
        self._counter = 0
        self._lock = threading.Lock()

    def next(self) -> int:
        with self._lock:
            now_sec = int(time.time())
            if now_sec == self._last_sec:
                self._counter += 1
            else:
                self._last_sec = now_sec
                self._counter = 0
            return now_sec * 1_000_000 + self._counter


# Aster V3 user-withdraw - three subtle invariants. all must hold.
#
# 1) Inner ``userSignature`` MUST be signed by USER (main wallet) PK,
#    not the agent PK - even if ``agent.canWithdraw=true``. canWithdraw
#    lets the agent CALL the endpoint (outer V3 auth); the inner
#    EIP-712 digest is validated against
#    ``userRequestInfo.userAddress = main``.


def build_withdraw_typed_data(
    *,
    chain_id: int,
    destination: str,
    asset: str,
    amount: str,
    fee: str,
    nonce: int,
    aster_chain: str = "Mainnet",
) -> dict[str, Any]:
    """Build the EIP-712 typed-data dict for a withdrawal action."""
    return {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            "Action": [
                {"name": "type", "type": "string"},
                {"name": "destination", "type": "address"},
                {"name": "destination Chain", "type": "string"},
                {"name": "token", "type": "string"},
                {"name": "amount", "type": "string"},
                {"name": "fee", "type": "string"},
                {"name": "nonce", "type": "uint256"},
                {"name": "aster chain", "type": "string"},
            ],
        },
        "primaryType": "Action",
        "domain": {
            "name": _WITHDRAW_DOMAIN_NAME,
            "version": _WITHDRAW_DOMAIN_VERSION,
            "chainId": chain_id,
            "verifyingContract": _WITHDRAW_VERIFYING_CONTRACT,
        },
        "message": {
            "type": "Withdraw",
            "destination": destination,
            "destination Chain": chain_name_for(chain_id),
            "token": asset,
            "amount": amount,
            "fee": fee,
            "nonce": nonce,
            "aster chain": aster_chain,
        },
    }


class AsterV3WithdrawSigner:
    """Signs the EIP-712 withdraw action."""

    def __init__(
        self,
        credentials: AgentCredentials,
        *,
        aster_chain: str = "Mainnet",
        nonce_gen: WithdrawNonceGenerator | None = None,
    ) -> None:
        # ``credentials.private_key`` here MUST be the main wallet PK (the EOA
        # matching ``user_address``), not the agent PK. The field name is a
        # holdover from the trading signer's AgentCredentials dataclass -
        # naming improvement deferred.
        self._creds = credentials
        self._aster_chain = aster_chain
        self._nonce_gen = nonce_gen or WithdrawNonceGenerator()

    def sign_with_nonce(
        self,
        *,
        chain_id: int,
        destination: str,
        asset: str,
        amount: str,
        fee: str,
        nonce: int,
    ) -> str:
        """Sign withdrawal action with a caller-supplied nonce; returns ``userSignature`` (with ``0x``
        prefix) only.
        """
        typed_data = build_withdraw_typed_data(
            chain_id=chain_id,
            destination=destination,
            asset=asset,
            amount=amount,
            fee=fee,
            nonce=nonce,
            aster_chain=self._aster_chain,
        )
        message = encode_typed_data(full_message=typed_data)
        signed = Account.sign_message(message, private_key=self._creds.private_key)
        sig_hex: str = "0x" + signed.signature.hex()
        self._verify_recovery(message, sig_hex)
        return sig_hex

    def sign(
        self,
        *,
        chain_id: int,
        destination: str,
        asset: str,
        amount: str,
        fee: str,
    ) -> tuple[str, str]:
        """Sign one withdrawal action; returns ``(userNonce, userSignature)``."""
        nonce = self._nonce_gen.next()
        typed_data = build_withdraw_typed_data(
            chain_id=chain_id,
            destination=destination,
            asset=asset,
            amount=amount,
            fee=fee,
            nonce=nonce,
            aster_chain=self._aster_chain,
        )
        message = encode_typed_data(full_message=typed_data)
        signed = Account.sign_message(message, private_key=self._creds.private_key)
        # Aster's docs example shows `userSignature=0x...` - with the 0x
        # prefix. eth_account's .hex() returns the raw hex (no prefix), so we
        # add it.
        sig_hex = "0x" + signed.signature.hex()
        self._verify_recovery(message, sig_hex)
        return str(nonce), sig_hex

    def _verify_recovery(self, message: Any, sig_hex: str) -> None:
        """Local round-trip: recover signer address from sig and assert it matches
        ``_creds.user_address``.
        """
        recovered = Account.recover_message(message, signature=sig_hex)
        expected = self._creds.user_address
        if recovered.lower() != expected.lower():
            raise RuntimeError(
                f"withdraw sig recovers to {recovered}, expected user_address={expected} - "
                f"keystore mismatch (PK doesn't correspond to configured user_address). "
                f"Check ASTER_USER_PRIVATE_KEY vs ASTER_USER_ADDRESS in env."
            )
