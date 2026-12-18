from __future__ import annotations

import base64
import logging
import os
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_UP
from typing import Any
from urllib.parse import quote

import aiohttp

LOGGER = logging.getLogger("vouchers_x.crypto")
BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def normalize_tron_address(address: str) -> str:
    """Normalize TRON Base58 (T...) or hex (0x... / 41...) to lowercase 40-char EVM hex."""
    cleaned = address.strip()
    if cleaned.startswith("0x") or cleaned.startswith("0X"):
        return cleaned[2:].lower().rjust(40, "0")[-40:]
    if len(cleaned) == 42 and cleaned.lower().startswith("41") and all(
        c in "0123456789abcdefABCDEF" for c in cleaned
    ):
        return cleaned[2:].lower()
    if cleaned.startswith("T"):
        num = 0
        for ch in cleaned:
            idx = BASE58_ALPHABET.find(ch)
            if idx < 0:
                return cleaned.lower()
            num = num * 58 + idx
        raw = num.to_bytes(25, "big")
        if raw[0] == 0x41:
            return raw[1:21].hex().lower()
    return cleaned.lower()


def normalize_ton_address(address: str) -> str:
    """Normalize TON user-friendly (EQ.../UQ...) or raw (0:hex) to raw workchain:hex."""
    cleaned = address.strip()
    if ":" in cleaned:
        wc, hex_part = cleaned.split(":", 1)
        return f"{wc.strip()}:{hex_part.strip().lower().rjust(64, '0')}"
    try:
        b64 = cleaned.replace("-", "+").replace("_", "/")
        padded = b64 + "=" * (-len(b64) % 4)
        raw = base64.b64decode(padded)
        if len(raw) == 36:
            workchain = int.from_bytes(raw[1:2], "big", signed=True)
            hash_part = raw[2:34].hex().lower()
            return f"{workchain}:{hash_part}"
    except Exception:
        pass
    return cleaned.lower()

USDT_CONTRACTS: dict[str, str] = {
    "TRC20": "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",
    "BEP20": "0x55d398326f99059fF775485246999027B3197955",
    "TON": "EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs",
    "SOLANA": "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
}

ERC20_TRANSFER_TOPIC = (
    "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
)

TX_HASH_PATTERNS: dict[str, re.Pattern[str]] = {
    "TRC20": re.compile(r"^[0-9a-fA-F]{64}$"),
    "BEP20": re.compile(r"^0x[0-9a-fA-F]{64}$"),
    "TON": re.compile(r"^[A-Za-z0-9+/=_-]{40,96}$"),
    "SOLANA": re.compile(r"^[1-9A-HJ-NP-Za-km-z]{64,96}$"),
    "BTC": re.compile(r"^[0-9a-fA-F]{64}$"),
}


@dataclass(frozen=True)
class VerificationResult:
    status: str  # "confirmed" | "verifying" | "failed"
    received_amount: str | None = None
    confirmations: int = 0
    reason: str | None = None


def normalize_tx_hash(network: str, raw_hash: str) -> str:
    cleaned = raw_hash.strip()
    if network == "BEP20" and not cleaned.startswith("0x") and len(cleaned) == 64:
        cleaned = f"0x{cleaned}"
    if network in {"TRC20", "BEP20", "BTC"}:
        return cleaned.lower()
    return cleaned


def validate_tx_hash_format(network: str, tx_hash: str) -> bool:
    pattern = TX_HASH_PATTERNS.get(network)
    return bool(pattern and pattern.fullmatch(tx_hash))


def evaluate_amount_match(
    received: Decimal, expected: Decimal
) -> tuple[bool, str | None]:
    if received <= Decimal("0"):
        return False, "No transfer amount was found for the store wallet."
    if received < expected:
        return (
            False,
            f"Underpayment detected: received {received.normalize()}, expected {expected.normalize()}.",
        )
    return True, None


def parse_trc20_verification(
    tx_info: dict[str, Any] | None,
    events_payload: dict[str, Any] | None,
    now_block: int | None,
    expected_wallet: str,
    expected_contract: str,
    expected_amount: Decimal,
    required_confirmations: int,
) -> VerificationResult:
    if not tx_info or not tx_info.get("id"):
        return VerificationResult(
            status="failed",
            reason="Transaction not found on TRON (TRC20). Check that you selected the right network.",
        )
    receipt = tx_info.get("receipt") or {}
    if receipt.get("result") and receipt.get("result") != "SUCCESS":
        return VerificationResult(
            status="failed",
            reason=f"TRON transaction failed on-chain ({receipt.get('result')}).",
        )

    block_number = tx_info.get("blockNumber")
    confirmations = (
        max(1, int(now_block) - int(block_number) + 1)
        if block_number is not None and now_block is not None
        else 0
    )

    matched_amount = Decimal("0")
    target_contract = normalize_tron_address(expected_contract)
    target_wallet = normalize_tron_address(expected_wallet)
    events = (events_payload or {}).get("data") or []
    for event in events:
        if event.get("event_name") != "Transfer":
            continue
        contract = normalize_tron_address(str(event.get("contract_address") or ""))
        if contract != target_contract:
            continue
        result_obj = event.get("result") or {}
        recipient = normalize_tron_address(str(result_obj.get("to") or ""))
        if recipient != target_wallet:
            continue
        raw_val = result_obj.get("value")
        if raw_val is not None:
            matched_amount += Decimal(str(raw_val)) / Decimal("1000000")

    if matched_amount <= Decimal("0"):
        return VerificationResult(
            status="failed",
            confirmations=confirmations,
            reason="No USDT (TRC20) transfer to the store wallet was found in this transaction.",
        )
    ok, err = evaluate_amount_match(matched_amount, expected_amount)
    if not ok:
        return VerificationResult(
            status="failed",
            received_amount=f"{matched_amount:.6f}".rstrip("0").rstrip("."),
            confirmations=confirmations,
            reason=err,
        )
    if confirmations < required_confirmations:
        return VerificationResult(
            status="verifying",
            received_amount=f"{matched_amount:.6f}".rstrip("0").rstrip("."),
            confirmations=confirmations,
            reason=f"Waiting for confirmations ({confirmations}/{required_confirmations}).",
        )
    return VerificationResult(
        status="confirmed",
        received_amount=f"{matched_amount:.6f}".rstrip("0").rstrip("."),
        confirmations=confirmations,
    )


def parse_bep20_verification(
    receipt: dict[str, Any] | None,
    latest_block_hex: str | None,
    expected_wallet: str,
    expected_contract: str,
    expected_amount: Decimal,
    required_confirmations: int,
) -> VerificationResult:
    if not receipt:
        return VerificationResult(
            status="failed",
            reason="Transaction receipt not found on BNB Smart Chain (BEP20).",
        )
    if str(receipt.get("status", "")).lower() != "0x1":
        return VerificationResult(
            status="failed",
            reason="BNB Smart Chain transaction reverted or failed.",
        )

    tx_block_hex = receipt.get("blockNumber")
    confirmations = 0
    if tx_block_hex and latest_block_hex:
        confirmations = max(1, int(latest_block_hex, 16) - int(tx_block_hex, 16) + 1)

    target_contract = expected_contract.lower()
    target_wallet_topic = expected_wallet.lower().removeprefix("0x").rjust(64, "0")
    matched_amount = Decimal("0")

    for log in receipt.get("logs") or []:
        if str(log.get("address") or "").lower() != target_contract:
            continue
        topics = log.get("topics") or []
        if len(topics) < 3:
            continue
        if str(topics[0]).lower() != ERC20_TRANSFER_TOPIC:
            continue
        to_topic = str(topics[2]).lower().removeprefix("0x").rjust(64, "0")
        if to_topic != target_wallet_topic:
            continue
        data_hex = str(log.get("data") or "0x0")
        raw_value = int(data_hex, 16)
        matched_amount += Decimal(raw_value) / Decimal("1000000000000000000")

    if matched_amount <= Decimal("0"):
        return VerificationResult(
            status="failed",
            confirmations=confirmations,
            reason="No USDT (BEP20) transfer to the store wallet was found in this transaction.",
        )
    ok, err = evaluate_amount_match(matched_amount, expected_amount)
    if not ok:
        return VerificationResult(
            status="failed",
            received_amount=f"{matched_amount:.6f}".rstrip("0").rstrip("."),
            confirmations=confirmations,
            reason=err,
        )
    if confirmations < required_confirmations:
        return VerificationResult(
            status="verifying",
            received_amount=f"{matched_amount:.6f}".rstrip("0").rstrip("."),
            confirmations=confirmations,
            reason=f"Waiting for confirmations ({confirmations}/{required_confirmations}).",
        )
    return VerificationResult(
        status="confirmed",
        received_amount=f"{matched_amount:.6f}".rstrip("0").rstrip("."),
        confirmations=confirmations,
    )


def parse_ton_verification(
    event_payload: dict[str, Any] | None,
    expected_wallet: str,
    expected_contract: str,
    expected_amount: Decimal,
    required_confirmations: int,
) -> VerificationResult:
    if not event_payload or not event_payload.get("actions"):
        return VerificationResult(
            status="failed",
            reason="Transaction event not found on TON network.",
        )
    if event_payload.get("in_progress"):
        return VerificationResult(
            status="verifying",
            confirmations=0,
            reason="TON transaction is still finalizing on-chain.",
        )

    matched_amount = Decimal("0")
    target_contract = normalize_ton_address(expected_contract)
    target_wallet = normalize_ton_address(expected_wallet)
    for action in event_payload.get("actions") or []:
        if action.get("type") != "JettonTransfer":
            continue
        if action.get("status") != "ok":
            continue
        jt = action.get("JettonTransfer") or {}
        jetton = jt.get("jetton") or {}
        master = normalize_ton_address(str(jetton.get("address") or ""))
        recipient = normalize_ton_address(
            str((jt.get("recipient") or {}).get("address") or "")
        )
        if master != target_contract or recipient != target_wallet:
            continue
        decimals = int(jetton.get("decimals", 6))
        raw_amount = jt.get("amount")
        if raw_amount is not None:
            matched_amount += Decimal(str(raw_amount)) / (Decimal(10) ** decimals)

    if matched_amount <= Decimal("0"):
        return VerificationResult(
            status="failed",
            reason="No USDT (TON Jetton) transfer to the store wallet was found in this transaction.",
        )
    ok, err = evaluate_amount_match(matched_amount, expected_amount)
    if not ok:
        return VerificationResult(
            status="failed",
            received_amount=f"{matched_amount:.6f}".rstrip("0").rstrip("."),
            reason=err,
        )
    return VerificationResult(
        status="confirmed",
        received_amount=f"{matched_amount:.6f}".rstrip("0").rstrip("."),
        confirmations=max(1, required_confirmations),
    )


def parse_solana_verification(
    tx_result: dict[str, Any] | None,
    expected_wallet: str,
    expected_contract: str,
    expected_amount: Decimal,
    required_confirmations: int,
) -> VerificationResult:
    if not tx_result:
        return VerificationResult(
            status="failed",
            reason="Transaction not found on Solana mainnet (or not yet finalized).",
        )
    meta = tx_result.get("meta") or {}
    if meta.get("err") is not None:
        return VerificationResult(
            status="failed",
            reason="Solana transaction failed on-chain.",
        )

    pre_map: dict[int, Decimal] = {}
    for entry in meta.get("preTokenBalances") or []:
        if (
            entry.get("mint") == expected_contract
            and entry.get("owner") == expected_wallet
        ):
            ui_amt = (entry.get("uiTokenAmount") or {}).get("uiAmountString")
            if ui_amt is not None:
                pre_map[int(entry["accountIndex"])] = Decimal(str(ui_amt))

    received = Decimal("0")
    for entry in meta.get("postTokenBalances") or []:
        if (
            entry.get("mint") == expected_contract
            and entry.get("owner") == expected_wallet
        ):
            ui_amt = (entry.get("uiTokenAmount") or {}).get("uiAmountString")
            if ui_amt is not None:
                idx = int(entry["accountIndex"])
                delta = Decimal(str(ui_amt)) - pre_map.get(idx, Decimal("0"))
                if delta > Decimal("0"):
                    received += delta

    if received <= Decimal("0"):
        return VerificationResult(
            status="failed",
            reason="No USDT (Solana SPL) transfer to the store wallet was found in this transaction.",
        )
    ok, err = evaluate_amount_match(received, expected_amount)
    if not ok:
        return VerificationResult(
            status="failed",
            received_amount=f"{received:.6f}".rstrip("0").rstrip("."),
            reason=err,
        )
    return VerificationResult(
        status="confirmed",
        received_amount=f"{received:.6f}".rstrip("0").rstrip("."),
        confirmations=max(1, required_confirmations),
    )


def parse_btc_verification(
    tx_payload: dict[str, Any] | None,
    tip_height: int | None,
    expected_wallet: str,
    expected_amount: Decimal,
    required_confirmations: int,
) -> VerificationResult:
    if not tx_payload or not tx_payload.get("txid"):
        return VerificationResult(
            status="failed",
            reason="Transaction not found on the Bitcoin network.",
        )

    matched_sats = 0
    for vout in tx_payload.get("vout") or []:
        if vout.get("scriptpubkey_address") == expected_wallet:
            matched_sats += int(vout.get("value") or 0)

    received = Decimal(matched_sats) / Decimal("100000000")
    status_obj = tx_payload.get("status") or {}
    confirmed = bool(status_obj.get("confirmed"))
    block_height = status_obj.get("block_height")
    confirmations = (
        max(1, int(tip_height) - int(block_height) + 1)
        if confirmed and tip_height is not None and block_height is not None
        else 0
    )

    if received <= Decimal("0"):
        return VerificationResult(
            status="failed",
            confirmations=confirmations,
            reason="No BTC output paying the store Bitcoin address was found in this transaction.",
        )
    ok, err = evaluate_amount_match(received, expected_amount)
    if not ok:
        return VerificationResult(
            status="failed",
            received_amount=f"{received:.8f}",
            confirmations=confirmations,
            reason=err,
        )
    if confirmations < required_confirmations:
        return VerificationResult(
            status="verifying",
            received_amount=f"{received:.8f}",
            confirmations=confirmations,
            reason=f"Waiting for Bitcoin confirmations ({confirmations}/{required_confirmations}).",
        )
    return VerificationResult(
        status="confirmed",
        received_amount=f"{received:.8f}",
        confirmations=confirmations,
    )


async def fetch_btc_usdt_rate() -> Decimal:
    urls = [
        "https://api.coinbase.com/v2/prices/BTC-USD/spot",
        "https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT",
    ]
    timeout = aiohttp.ClientTimeout(total=8)
    async with aiohttp.ClientSession(timeout=timeout) as client:
        for url in urls:
            try:
                async with client.get(url) as resp:
                    if resp.status != 200:
                        continue
                    data = await resp.json()
                    if "data" in data and "amount" in data["data"]:
                        return Decimal(str(data["data"]["amount"]))
                    if "price" in data:
                        return Decimal(str(data["price"]))
            except Exception:
                continue
    raise RuntimeError("Live BTC/USDT exchange rate is temporarily unavailable.")


def usdt_minor_to_btc_amount(usdt_minor: int, btc_usdt_rate: Decimal) -> str:
    usdt = Decimal(usdt_minor) / Decimal(100)
    btc = (usdt / btc_usdt_rate).quantize(Decimal("0.00000001"), rounding=ROUND_UP)
    return f"{btc:.8f}"


async def verify_blockchain_transaction(
    network: str,
    tx_hash: str,
    wallet_address: str,
    expected_amount_str: str,
    required_confirmations: int,
    token_contract: str | None = None,
) -> VerificationResult:
    try:
        expected_amount = Decimal(expected_amount_str)
    except InvalidOperation:
        return VerificationResult(status="failed", reason="Invalid expected payment amount.")

    contract = token_contract or USDT_CONTRACTS.get(network, "")
    timeout = aiohttp.ClientTimeout(total=15)

    try:
        async with aiohttp.ClientSession(timeout=timeout) as client:
            if network == "TRC20":
                base = os.environ.get("TRONGRID_API_URL", "https://api.trongrid.io").rstrip("/")
                headers: dict[str, str] = {}
                api_key = os.environ.get("TRONGRID_API_KEY", "").strip()
                if api_key:
                    headers["TRON-PRO-API-KEY"] = api_key
                async with client.post(
                    f"{base}/wallet/gettransactioninfobyid",
                    json={"value": tx_hash},
                    headers=headers,
                ) as r1:
                    tx_info = await r1.json() if r1.status == 200 else None
                async with client.get(
                    f"{base}/v1/transactions/{tx_hash}/events",
                    headers=headers,
                ) as r2:
                    events_payload = await r2.json() if r2.status == 200 else None
                now_block = None
                async with client.post(
                    f"{base}/wallet/getnowblock", headers=headers
                ) as r3:
                    if r3.status == 200:
                        nb = await r3.json()
                        now_block = (
                            (nb.get("block_header") or {})
                            .get("raw_data", {})
                            .get("number")
                        )
                return parse_trc20_verification(
                    tx_info,
                    events_payload,
                    now_block,
                    wallet_address,
                    contract,
                    expected_amount,
                    required_confirmations,
                )

            if network == "BEP20":
                rpc_url = os.environ.get(
                    "BSC_RPC_URL", "https://bsc-dataseed.binance.org"
                ).strip()
                async with client.post(
                    rpc_url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "eth_getTransactionReceipt",
                        "params": [tx_hash],
                    },
                ) as r1:
                    receipt = (await r1.json()).get("result") if r1.status == 200 else None
                async with client.post(
                    rpc_url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "eth_blockNumber",
                        "params": [],
                    },
                ) as r2:
                    latest_block = (
                        (await r2.json()).get("result") if r2.status == 200 else None
                    )
                return parse_bep20_verification(
                    receipt,
                    latest_block,
                    wallet_address,
                    contract,
                    expected_amount,
                    required_confirmations,
                )

            if network == "TON":
                base = os.environ.get("TONAPI_URL", "https://tonapi.io").rstrip("/")
                headers = {}
                api_key = os.environ.get("TONAPI_KEY", "").strip()
                if api_key:
                    headers["Authorization"] = f"Bearer {api_key}"
                async with client.get(
                    f"{base}/v2/events/{quote(tx_hash, safe='')}", headers=headers
                ) as r1:
                    payload = await r1.json() if r1.status == 200 else None
                return parse_ton_verification(
                    payload,
                    wallet_address,
                    contract,
                    expected_amount,
                    required_confirmations,
                )

            if network == "SOLANA":
                rpc_url = os.environ.get(
                    "SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com"
                ).strip()
                async with client.post(
                    rpc_url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "getTransaction",
                        "params": [
                            tx_hash,
                            {
                                "encoding": "jsonParsed",
                                "commitment": "finalized",
                                "maxSupportedTransactionVersion": 0,
                            },
                        ],
                    },
                ) as r1:
                    tx_result = (
                        (await r1.json()).get("result") if r1.status == 200 else None
                    )
                return parse_solana_verification(
                    tx_result,
                    wallet_address,
                    contract,
                    expected_amount,
                    required_confirmations,
                )

            if network == "BTC":
                base = os.environ.get(
                    "BTC_API_URL", "https://mempool.space/api"
                ).rstrip("/")
                async with client.get(f"{base}/tx/{tx_hash}") as r1:
                    tx_payload = await r1.json() if r1.status == 200 else None
                tip_height = None
                async with client.get(f"{base}/blocks/tip/height") as r2:
                    if r2.status == 200:
                        tip_height = int((await r2.text()).strip())
                return parse_btc_verification(
                    tx_payload,
                    tip_height,
                    wallet_address,
                    expected_amount,
                    required_confirmations,
                )
    except Exception as exc:
        LOGGER.warning("Blockchain verification error on %s: %s", network, exc)
        return VerificationResult(
            status="verifying",
            reason="Blockchain node temporarily unreachable. Tap Check Status shortly.",
        )

    return VerificationResult(status="failed", reason=f"Unsupported network: {network}")
