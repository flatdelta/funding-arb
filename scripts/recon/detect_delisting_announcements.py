"""Venue delisting-announcements watcher.

Everything the bot knows about a delisting today is reactive - the market list flips, the quote
probe refuses - and arrives once the wind-down has begun. Venues ANNOUNCE removals days earlier on
their notice boards.

    data_ccxt/market/delisting_symbols.json         <- consumed by the bot
    data_ccxt/market/delisting_watcher_state.json   <- seen ids + fetch status

Verified endpoints (all public, no keys):
    binance  bapi catalog 161 ("Delisting")
    okx      /api/v5/support/announcements?annType=announcements-delistings
    kucoin   /api/v3/announcements?annType=delistings
    bitget   /api/v2/public/annoucements?annType=symbol_delisting  # codespell:ignore annoucements
             (sic - the venue's own path misspells "announcements")

Symbol extraction is deliberately conservative-with-provenance: every entry carries the announcement
id and title it came from, the file is hot-reloaded, and pruning a false positive is one line of
JSON - while a MISSED delisting is a leg that dies mid-position. Spot-only notices may therefore
block a perp entry on that venue: acceptable, a venue removing an asset's markets is not where a new
leg belongs.

Two-zeros discipline: per-venue fetch status lives in the state file (``last_ok_at`` /
``last_error``). "No new announcements" and "the feed errored" are different facts and are recorded
as such; a venue that errors never silently reads as quiet.

Usage:
    uv run python scripts/recon/detect_delisting_announcements.py            # poll, print new, update files
    uv run python scripts/recon/detect_delisting_announcements.py --dry-run  # poll + print, write nothing
    uv run python scripts/recon/detect_delisting_announcements.py --selftest # connectivity only
"""

from __future__ import annotations

import argparse
import json
import re
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[2]
BLACKLIST_PATH = REPO_ROOT / "data_ccxt/market/delisting_symbols.json"
STATE_PATH = REPO_ROOT / "data_ccxt/market/delisting_watcher_state.json"

_UA = {"User-Agent": "Mozilla/5.0 (delisting-watcher; funding-arb)"}


@dataclass(frozen=True)
class Announcement:
    venue: str
    ann_id: str
    title: str
    published_ms: int | None = None


def _get_json(url: str, timeout: float = 30.0) -> Any:
    req = urllib.request.Request(url, headers=_UA)  # noqa: S310 - fixed https endpoints below
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        return json.loads(resp.read().decode())


# Venue adapters - each returns the newest page of delisting notices


def fetch_binance() -> list[Announcement]:
    payload = _get_json(
        "https://www.binance.com/bapi/apex/v1/public/apex/cms/article/list/query"
        "?type=1&pageNo=1&pageSize=20&catalogId=161"
    )
    articles = payload["data"]["catalogs"][0]["articles"]
    return [
        Announcement("binance", str(a["id"]), str(a["title"]), a.get("releaseDate"))
        for a in articles
    ]


def fetch_okx() -> list[Announcement]:
    payload = _get_json("https://www.okx.com/api/v5/support/announcements?annType=announcements-delistings")
    details = payload["data"][0]["details"]
    return [
        Announcement("okx", str(d["url"]), str(d["title"]), int(d["pTime"]) if d.get("pTime") else None)
        for d in details
    ]


def fetch_kucoin() -> list[Announcement]:
    payload = _get_json("https://api.kucoin.com/api/v3/announcements?annType=delistings&lang=en_US&pageSize=20")
    items = payload["data"]["items"]
    return [
        Announcement("kucoin", str(i["annId"]), str(i["annTitle"]), i.get("cTime"))
        for i in items
    ]


def fetch_bitget() -> list[Announcement]:
    # The venue's own path misspells "announcements" - do not fix it.
    payload = _get_json(
        "https://api.bitget.com/api/v2/public/annoucements"  # codespell:ignore annoucements
        "?language=en_US&annType=symbol_delisting"
    )
    return [
        Announcement("bitget", str(a["annId"]), str(a["annTitle"]), int(a["cTime"]) if a.get("cTime") else None)
        for a in payload["data"]
    ]


FETCHERS = {
    "binance": fetch_binance,
    "okx": fetch_okx,
    "kucoin": fetch_kucoin,
    "bitget": fetch_bitget,
}


# Instrument-status adapters (v2)
# Each returns {normalised_symbol: human_reason} for states that must not
# receive a NEW leg.


def _canon(base: str) -> str:
    """The dataset's canonical form: BASE + USDT, whatever the venue quotes."""
    return f"{base}USDT"


def _strip_quote(contract_name: str) -> str:
    """edgex-style names: BTCUSD / BTCUSDC / BTCUSDT -> BTC."""
    for quote in ("USDC", "USDT", "USD"):
        if contract_name.endswith(quote):
            return contract_name[: -len(quote)]
    return contract_name


def _ms_future(ms: object) -> bool:
    try:
        return int(ms) > datetime.now(UTC).timestamp() * 1000
    except (TypeError, ValueError):
        return False


def _status_binance_like(url: str, *, perp_only: bool) -> dict[str, str]:
    d = _get_json(url)
    out = {}
    for s in d["symbols"]:
        if perp_only and s.get("contractType") != "PERPETUAL":
            continue
        if s.get("quoteAsset") != "USDT":
            continue  # a settling BTCUSDC contract is not our BTCUSDT leg
        if s.get("status") == "SETTLING" and _ms_future(s.get("deliveryDate")):
            out[_canon(str(s["baseAsset"]))] = f"SETTLING, delivery {s['deliveryDate']}"
    return out


def status_binance() -> dict[str, str]:
    return _status_binance_like("https://fapi.binance.com/fapi/v1/exchangeInfo", perp_only=True)


def status_aster() -> dict[str, str]:
    return _status_binance_like("https://fapi.asterdex.com/fapi/v1/exchangeInfo", perp_only=False)


def status_bybit() -> dict[str, str]:
    # 821 instruments against the 1000-per-page cap today - paginate by cursor
    # so one listing wave never silently truncates the sweep.
    rows: list[dict] = []
    cursor = ""
    for _ in range(10):
        url = "https://api.bybit.com/v5/market/instruments-info?category=linear&limit=1000"
        if cursor:
            url += f"&cursor={cursor}"
        d = _get_json(url)
        rows.extend(d["result"]["list"])
        cursor = d["result"].get("nextPageCursor") or ""
        if not cursor:
            break
    out = {}
    for i in rows:
        if i.get("quoteCoin") != "USDT":
            continue
        if i.get("contractType") == "LinearPerpetual" and i.get("deliveryTime") not in (None, "", "0", 0):
            out[_canon(str(i["baseCoin"]))] = f"deliveryTime {i['deliveryTime']} (status {i.get('status')})"
    return out


def status_okx() -> dict[str, str]:
    d = _get_json("https://www.okx.com/api/v5/public/instruments?instType=SWAP")
    out = {}
    for i in d["data"]:
        inst_id = str(i["instId"])
        if "-USDT-" not in inst_id:
            continue  # BTC-USD-SWAP is the coin-margined contract, not our leg
        if i.get("state") not in ("live", "preopen") or i.get("expTime"):
            out[_canon(inst_id.split("-")[0])] = f"state {i.get('state')}, expTime {i.get('expTime') or '-'}"
    return out


def status_gate() -> dict[str, str]:
    d = _get_json("https://api.gateio.ws/api/v4/futures/usdt/contracts")
    return {str(c["name"]).replace("_", ""): "in_delisting" for c in d if c.get("in_delisting")}


def status_kucoin() -> dict[str, str]:
    d = _get_json("https://api-futures.kucoin.com/api/v1/contracts/active")
    out = {}
    for c in d["data"]:
        if c.get("quoteCurrency") not in (None, "USDT"):
            continue  # XBTUSDM-style coin-margined contracts are not our leg
        if c.get("status") != "Open":
            base = str(c.get("baseCurrency") or "").upper()
            if base == "XBT":
                base = "BTC"
            if base:
                out[_canon(base)] = f"status {c.get('status')}"
    return out


def status_mexc() -> dict[str, str]:
    d = _get_json("https://contract.mexc.com/api/v1/contract/detail")
    # state enum: 0 enabled, 1 delivery, 2 completed, 3 offline, 4 paused.
    return {
        str(c["symbol"]).replace("_", ""): f"state {c['state']}"
        for c in d["data"]
        if c.get("state") != 0 and str(c["symbol"]).endswith("_USDT")
    }


def status_bingx() -> dict[str, str]:
    d = _get_json("https://open-api.bingx.com/openApi/swap/v2/quote/contracts")
    out = {}
    for c in d["data"]:
        if str(c.get("apiStateOpen")).lower() == "false" and str(c["symbol"]).endswith("-USDT"):
            out[str(c["symbol"]).replace("-", "")] = f"apiStateOpen=false (status {c.get('status')})"
    return out


def status_htx() -> dict[str, str]:
    d = _get_json("https://api.hbdm.com/linear-swap-api/v1/swap_contract_info")
    # contract_status: 1 trading; 3 suspended; 5/6/7 settlement states.
    return {
        str(c["contract_code"]).replace("-", ""): f"contract_status {c['contract_status']}"
        for c in d["data"]
        if c.get("contract_status") != 1
    }


def status_hyperliquid() -> dict[str, str]:
    req = urllib.request.Request(
        "https://api.hyperliquid.xyz/info",
        data=json.dumps({"type": "meta"}).encode(),
        headers={**_UA, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
        d = json.loads(resp.read().decode())
    return {_canon(str(u["name"])): "isDelisted" for u in d["universe"] if u.get("isDelisted")}


def status_edgex() -> dict[str, str]:
    d = _get_json("https://pro.edgex.exchange/api/v1/public/meta/getMetaData")
    return {
        _canon(_strip_quote(str(c["contractName"]))): "enableOpenPosition=false"
        for c in d["data"]["contractList"]
        if not c.get("enableOpenPosition") and c.get("contractName")
    }


def status_extended() -> dict[str, str]:
    d = _get_json("https://api.starknet.extended.exchange/api/v1/info/markets")
    out = {}
    for m in d["data"]:
        if m.get("status") in ("DELISTED", "REDUCE_ONLY"):
            base = str(m.get("name", "")).split("-")[0]
            if base:
                out[_canon(base)] = f"status {m['status']}"
    return out


def status_backpack() -> dict[str, str]:
    d = _get_json("https://api.backpack.exchange/api/v1/markets")
    out = {}
    for m in d:
        if m.get("marketType") == "PERP" and m.get("orderBookState") != "Open":
            base = str(m.get("symbol", "")).split("_")[0]
            if base:
                out[_canon(base)] = f"orderBookState {m.get('orderBookState')}"
    return out


def status_bitget() -> dict[str, str]:
    d = _get_json("https://api.bitget.com/api/v2/mix/market/contracts?productType=usdt-futures")
    # symbolStatus: normal / limit_open / restrictedAPI / maintain / off.
    return {
        str(c["symbol"]): f"symbolStatus {c['symbolStatus']}"
        for c in d["data"]
        if c.get("symbolStatus") != "normal"
    }


def status_dydx() -> dict[str, str]:
    d = _get_json("https://indexer.dydx.trade/v4/perpetualMarkets")
    # status: ACTIVE / FINAL_SETTLEMENT / CANCEL_ONLY / POST_ONLY / INITIALIZING.
    out = {}
    for name, m in d["markets"].items():
        if m.get("status") not in ("ACTIVE", "INITIALIZING"):
            out[_canon(str(name).split("-")[0])] = f"status {m.get('status')}"
    return out


def status_apex() -> dict[str, str]:
    d = _get_json("https://omni.apex.exchange/api/v3/symbols")
    contracts = d["data"]["contractConfig"]["perpetualContract"]
    # crossSymbolName is already the dataset canon (BTCUSDT).
    return {
        str(c["crossSymbolName"]): "enableOpenPosition=false"
        for c in contracts
        if not c.get("enableOpenPosition") and c.get("crossSymbolName")
    }


def status_coinw() -> dict[str, str]:
    d = _get_json("https://api.coinw.com/v1/perpum/instruments")
    # status: online / pretest (pre-launch) / offline; anything not online must
    # not receive a leg.
    return {
        _canon(str(c["name"])): f"status {c['status']}"
        for c in d["data"]
        if c.get("status") != "online" and c.get("name")
    }


def status_lighter() -> dict[str, str]:
    d = _get_json("https://mainnet.zklighter.elliot.ai/api/v1/orderBooks")
    books = d.get("order_books", [])
    return {
        _canon(str(b["symbol"])): f"status {b.get('status')}"
        for b in books
        if b.get("status") != "active" and b.get("symbol")
    }


STATUS_FETCHERS = {
    "binance": status_binance,
    "aster": status_aster,
    "bybit": status_bybit,
    "okx": status_okx,
    "gate": status_gate,
    "kucoin": status_kucoin,
    "mexc": status_mexc,
    "bingx": status_bingx,
    "htx": status_htx,
    "hyperliquid": status_hyperliquid,
    "edgex": status_edgex,
    "extended": status_extended,
    "backpack": status_backpack,
    "bitget": status_bitget,
    "dydx": status_dydx,
    "apex": status_apex,
    "coinw": status_coinw,
    "lighter": status_lighter,
}
# 18 of 19 venues covered.


# Symbol extraction

# Words that look like tickers but are prose. Extended empirically - a false
# positive blocks entries on one venue until pruned (cheap); a missed symbol is
# a dying leg (expensive).
_STOPWORDS = frozenset(
    ["THE", "AND", "OF", "ON", "FOR", "TO", "IN", "WILL", "ABOUT", "NOTICE", "REMOVAL", "REMOVE", "DELIST", "DELISTING", "DELISTED", "MARGIN", "TRADING", "PAIRS", "PAIR", "SPOT", "FUTURES", "PERPETUAL", "PERP", "CONTRACT", "CONTRACTS", "TOKEN", "TOKENS", "PROJECTS", "CERTAIN", "THEIR", "ASSOCIATED", "SUPPORT", "CRYPTO", "MIGRATION", "SERVICE", "SERVICES", "UPDATE", "UPDATES", "ANNOUNCEMENT", "IMPORTANT", "BINANCE", "OKX", "KUCOIN", "BITGET", "USDT", "USDC", "USD", "BUSD", "FDUSD", "EUR", "TRY", "COIN", "COIN-MARGINED", "CROSS", "ISOLATED", "API", "WEB", "APP", "LIST", "LISTS", "QUANTO"]
)

_PERP_RE = re.compile(r"\b([A-Z0-9]{1,10})USDT\b")
_TICKER_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,9})\b")


def extract_symbols(title: str) -> frozenset[str]:
    """Symbols (normalised BASEUSDT) named by an announcement title."""
    out: set[str] = set()
    for base in _PERP_RE.findall(title):
        if base and base not in _STOPWORDS:
            out.add(f"{base}USDT")
    for word in _TICKER_RE.findall(title):
        if word in _STOPWORDS or len(word) < 2:
            continue
        if word.endswith("USDT"):
            continue  # already captured with its quote above
        out.add(f"{word}USDT")
    return frozenset(out)


# State + blacklist maintenance


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _dump(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=1, sort_keys=True))
    tmp.replace(path)


def run(*, write: bool) -> int:
    now = datetime.now(UTC).isoformat()
    state = _load(STATE_PATH)
    blacklist = _load(BLACKLIST_PATH)
    seen: dict[str, list[str]] = state.setdefault("seen", {})
    status: dict[str, dict] = state.setdefault("status", {})
    new_total = 0

    for venue, fetcher in FETCHERS.items():
        try:
            announcements = fetcher()
        except Exception as exc:
            status[venue] = {**status.get(venue, {}), "last_error": f"{type(exc).__name__}: {exc}"[:200], "last_error_at": now}
            print(f"!! {venue}: fetch failed - {type(exc).__name__}: {str(exc)[:120]}")
            continue
        status[venue] = {"last_ok_at": now, "fetched": len(announcements), "last_error": None}
        seen_ids = set(seen.get(venue, []))
        for ann in announcements:
            if ann.ann_id in seen_ids:
                continue
            seen_ids.add(ann.ann_id)
            new_total += 1
            symbols = extract_symbols(ann.title)
            print(f"NEW [{venue}] {ann.title}")
            print(f"     symbols: {sorted(symbols) if symbols else '(none extracted)'}")
            venue_map = blacklist.setdefault(venue, {})
            for sym in symbols:
                venue_map.setdefault(sym, {"ann_id": ann.ann_id, "title": ann.title[:160], "seen_at": now})
        seen[venue] = sorted(seen_ids)[-500:]  # bounded state

    # Instrument statuses: rebuilt from scratch every run
    probe: dict[str, dict] = state.setdefault("status_probe", {})
    fresh: dict[str, dict[str, str]] = {}
    for venue, checker in STATUS_FETCHERS.items():
        try:
            fresh[venue] = checker()
            probe[venue] = {"last_ok_at": now, "blocked": len(fresh[venue]), "last_error": None}
        except Exception as exc:
            probe[venue] = {**probe.get(venue, {}), "last_error": f"{type(exc).__name__}: {exc}"[:200], "last_error_at": now}
            print(f"!! {venue}: status probe failed - {type(exc).__name__}: {str(exc)[:120]}")
    for venue, reasons in fresh.items():
        venue_map = blacklist.setdefault(venue, {})
        before = {s for s, meta in venue_map.items() if isinstance(meta, dict) and meta.get("source") == "status"}
        for sym in before - set(reasons):
            del venue_map[sym]
            print(f"LIFTED [{venue}] {sym} - venue no longer reports a blocking status")
        for sym, reason in reasons.items():
            existing = venue_map.get(sym)
            if existing is None or existing.get("source") == "status":
                if sym not in before:
                    print(f"STATUS [{venue}] {sym}: {reason}")
                venue_map[sym] = {"source": "status", "reason": reason, "seen_at": now}

    if write:
        _dump(STATE_PATH, state)
        _dump(BLACKLIST_PATH, blacklist)
        print(f"== wrote {BLACKLIST_PATH.name}: " + ", ".join(f"{v}:{len(s)}" for v, s in sorted(blacklist.items())))
    else:
        print("== dry-run: nothing written")
    return new_total


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="poll and print, write nothing")
    parser.add_argument("--selftest", action="store_true", help="connectivity check only")
    args = parser.parse_args()
    if args.selftest:
        for venue, fetcher in FETCHERS.items():
            try:
                n = len(fetcher())
                print(f"ok {venue}: {n} announcements")
            except Exception as exc:
                print(f"!! {venue}: {type(exc).__name__}: {str(exc)[:120]}")
        for venue, checker in STATUS_FETCHERS.items():
            try:
                blocked = checker()
                print(f"ok {venue} status: {len(blocked)} blocking")
            except Exception as exc:
                print(f"!! {venue} status: {type(exc).__name__}: {str(exc)[:120]}")
        return
    new = run(write=not args.dry_run)
    print(f"== {new} new announcement(s)")


if __name__ == "__main__":
    main()
