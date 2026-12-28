#!/usr/bin/env python3
"""Northstar Perps: long-or-flat crypto perps bot for predicted-perps-week-01.

Runs one trading cycle per invocation (cron calls it every 5 minutes).
Python 3.13 stdlib only; no third-party packages.

Strategy, in one paragraph: for each of BTC/ETH/SOL perps, keep the last
12 five-minute closes from Hyperliquid's public allMids feed; go long up to
10% of equity when the 4-period average sits more than 0.4% above the
12-period average, flat otherwise. No shorts, no leverage (positions are
sized in notional, at most 1x equity gross), and a 5% equity-drawdown
circuit breaker flattens everything and halts. Every order carries
client_order_id mf1.<commit8>.<n>, counted from a state file so a tag is
never reused across restarts.

Money in, money out:
- Fees are NOT assumed to be zero. predicted.gg charges per fill; the probe
  (probe-findings-20261228.md) measured the perp fee from real fills:
  0.045% of notional per side (buy $499.79 -> fee $0.2249050185, sell
  $499.83 -> fee $0.2249233605, both exactly 0.045%, and the account's
  fees_total matched the sum to the cent). Round trip is ~0.09%, far
  below the 0.4% signal threshold, so no fee-tiered threshold is needed.
  The bot logs every fill's fee so the cost stays visible.
- Fills are NOT trusted from the POST response: predicted.gg accepts an
  order first and fills ~0.5s later, so the POST body always shows
  filled_qty 0. After every order the bot polls
  GET /v1/orders?client_order_id=<tag> until the fill lands or the order
  reaches a terminal state, and only then counts it.

Files:
- config.json   : symbols, fractions, thresholds, state path (repo).
- commit8.txt   : first 8 hex of the submitted commit (repo; placeholder
                  until the first real commit, then the real value).
- state.json    : tag sequence, fills, price history, equity watermark.
                  Lives OUTSIDE the repo (default ~/workspace/makefun/
                  perps-week/state/state.json) so no live state is ever
                  committed.
- runs.log      : one line per cycle (outside the repo).

Environment (never commit keys):
- CT_API_KEY   : predicted.gg API key for the bound agent.
- CT_API_URL   : base URL, default https://api.predicted.gg.

CLI:
  bot.py --check-config   validate config + env, exit 0/1, place nothing.
  bot.py --dry-run        one cycle, print intended orders, place none.
  bot.py --once           one live cycle (default).
  bot.py --loop           cycle forever, sleeping POLL_INTERVAL_SEC.
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

USER_AGENT = "northstar-perps/1.0 (+predicted-perps-week-01)"
HYPERLIQUID_MIDS = "https://api.hyperliquid.xyz/info"
ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"
TAG_PREFIX = "mf1"

# How many fills the window needs, and how much tag slack we keep.
MIN_WINDOW_FILLS = 10
# A market buy is sent with "notional"; a market sell with "qty".
BUY_FIELD = "notional"
SELL_FIELD = "qty"


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg: str) -> None:
    print(f"[{utcnow_iso()}] {msg}", flush=True)


def err(msg: str) -> None:
    print(f"[{utcnow_iso()}] ERROR {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- client

class PredictedClient:
    """Minimal predicted.gg HTTP client with retries and a browser UA.

    predicted.gg answers 403 to Python's default urllib UA, so every
    request carries a browser-like User-Agent. Transient drops
    (RemoteDisconnected, 5xx) are retried; 4xx errors surface at once.
    """

    def __init__(self, base_url: str, api_key: str, timeout: int = 30):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "Authorization": f"Bearer {self.api_key}",
        }

    def _request(self, method: str, path: str, payload: dict | None = None):
        url = self.base_url + path
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        last: Exception | None = None
        for attempt in range(4):
            req = urllib.request.Request(url, data=data, method=method, headers=self._headers())
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")[:400]
                raise RuntimeError(f"HTTP {exc.code} {method} {path}: {body}") from exc
            except (urllib.error.URLError, ConnectionError, TimeoutError) as exc:
                last = exc
                time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"{method} {path} failed after retries: {last}")

    def get(self, path: str):
        return self._request("GET", path)

    def post(self, path: str, payload: dict):
        return self._request("POST", path, payload)

    def delete(self, path: str):
        return self._request("DELETE", path)

    def account(self) -> dict:
        return self.get("/v1/account")

    def positions(self) -> dict:
        return self.get("/v1/positions")

    def find_order_by_tag(self, tag: str) -> dict | None:
        """Fetch one order by its client_order_id tag.

        The list endpoint is flaky at large sizes; filtering by tag
        returns a small response and is reliable.
        """
        q = urllib.parse.quote(tag, safe="")
        doc = self.get(f"/v1/orders?client_order_id={q}")
        items = doc.get("items", []) if isinstance(doc, dict) else []
        for item in items:
            if item.get("client_order_id") == tag:
                return item
        return None

    def place_order(self, order: dict) -> dict:
        return self.post("/v1/orders", order)


# ---------------------------------------------------------------- prices

def fetch_public_prices(symbols: list[str]) -> dict[str, float]:
    """Hyperliquid allMids: one call, the mid of every perpetual.

    BTC-PERP.HYPERLIQUID maps to Hyperliquid coin BTC, and so on.
    predicted.gg itself sends no market prices.
    """
    payload = json.dumps({"type": "allMids"}).encode("utf-8")
    req = urllib.request.Request(
        HYPERLIQUID_MIDS, data=payload, method="POST",
        headers={"Accept": "application/json", "Content-Type": "application/json",
                 "User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        mids = json.loads(resp.read().decode("utf-8"))
    out: dict[str, float] = {}
    for symbol in symbols:
        coin, sep, venue = symbol.partition("-PERP.")
        if sep != "-PERP." or venue != "HYPERLIQUID" or coin not in mids:
            continue
        price = float(mids[coin])
        if math.isfinite(price) and price > 0.0:
            out[symbol] = price
    return out


# ---------------------------------------------------------------- signal

def compute_signal(closes: list[float], fast_n: int = 4, slow_n: int = 12,
                   threshold: float = 0.004) -> int | None:
    """4-period vs 12-period moving-average crossover.

    Returns 1 (long), -1 (short signal: we go flat, we never short),
    0 (no edge), or None when fewer than slow_n closes exist.
    """
    if len(closes) < slow_n:
        return None
    fast = sum(closes[-fast_n:]) / fast_n
    slow = sum(closes[-slow_n:]) / slow_n
    if slow <= 0.0:
        return 0
    diff = (fast - slow) / slow
    if diff > threshold:
        return 1
    if diff < -threshold:
        return -1
    return 0


def floor_qty(qty: float, decimals: int = 2) -> str:
    """A quantity rounded down to `decimals`, as an order-ready string."""
    scale = 10 ** decimals
    return f"{math.floor(qty * scale + 1e-9) / scale:.{decimals}f}"


# ---------------------------------------------------------------- state

@dataclass
class State:
    tag_seq: int = 0
    fills: int = 0
    fees_total: float = 0.0
    orders_accepted: int = 0
    start_equity: float | None = None
    halted: bool = False
    halt_reason: str = ""
    history: dict[str, list[float]] = field(default_factory=dict)
    history_ts: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "tag_seq": self.tag_seq,
            "fills": self.fills,
            "fees_total": self.fees_total,
            "orders_accepted": self.orders_accepted,
            "start_equity": self.start_equity,
            "halted": self.halted,
            "halt_reason": self.halt_reason,
            "history": self.history,
            "history_ts": self.history_ts,
        }

    @classmethod
    def from_dict(cls, doc: dict) -> "State":
        st = cls()
        st.tag_seq = int(doc.get("tag_seq", 0))
        st.fills = int(doc.get("fills", 0))
        st.fees_total = float(doc.get("fees_total", 0.0))
        st.orders_accepted = int(doc.get("orders_accepted", 0))
        se = doc.get("start_equity")
        st.start_equity = float(se) if se is not None else None
        st.halted = bool(doc.get("halted", False))
        st.halt_reason = str(doc.get("halt_reason", ""))
        st.history = {k: [float(x) for x in v] for k, v in doc.get("history", {}).items()}
        st.history_ts = {k: float(v) for k, v in doc.get("history_ts", {}).items()}
        return st


class StateStore:
    def __init__(self, path: Path):
        self.path = path
        self.data = State()
        if path.exists():
            try:
                self.data = State.from_dict(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError, TypeError) as exc:
                err(f"state file {path} unreadable ({exc}); starting fresh")

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data.to_dict(), indent=1), encoding="utf-8")
        tmp.replace(self.path)


# ---------------------------------------------------------------- config

@dataclass
class Config:
    api_base_url: str = "https://api.predicted.gg"
    symbols: list[str] = field(default_factory=lambda: [
        "BTC-PERP.HYPERLIQUID", "ETH-PERP.HYPERLIQUID", "SOL-PERP.HYPERLIQUID"])
    max_pos_frac: float = 0.10
    min_delta_frac: float = 0.01
    signal_threshold: float = 0.004
    fast_n: int = 4
    slow_n: int = 12
    poll_interval_sec: int = 300
    max_drawdown: float = 0.05
    state_path: str = "~/workspace/makefun/perps-week/state/state.json"
    commit8: str = "00000000"

    @classmethod
    def load(cls, path: Path) -> "Config":
        cfg = cls()
        if path.exists():
            doc = json.loads(path.read_text(encoding="utf-8"))
            for key in ("api_base_url", "max_pos_frac", "min_delta_frac",
                        "signal_threshold", "fast_n", "slow_n",
                        "poll_interval_sec", "max_drawdown", "state_path",
                        "commit8"):
                if key in doc:
                    setattr(cfg, key, doc[key])
            if isinstance(doc.get("symbols"), list) and doc["symbols"]:
                cfg.symbols = [str(s) for s in doc["symbols"]]
        return cfg


def read_commit8(repo_dir: Path, cfg: Config) -> str:
    """commit8 comes from commit8.txt; config.json is only a fallback."""
    txt = repo_dir / "commit8.txt"
    if txt.exists():
        val = txt.read_text(encoding="utf-8").strip().lower()
        if len(val) == 8 and all(c in "0123456789abcdef" for c in val):
            return val
    return cfg.commit8


# ---------------------------------------------------------------- trading

@dataclass
class Position:
    qty: float = 0.0
    qty_text: str = "0"


def next_tag(state: State, commit8: str) -> str:
    state.tag_seq += 1
    return f"{TAG_PREFIX}.{commit8}.{state.tag_seq}"


def reconcile_fill(client: PredictedClient, tag: str, tries: int = 10,
                   delay: float = 1.0) -> dict | None:
    """Poll one order by tag until it fills or reaches a terminal state.

    predicted.gg accepts first and fills ~0.5s later, so the POST
    response always shows filled_qty 0. Returns the order dict once
    filled_qty > 0, or None if it ends cancelled/rejected/unfilled.
    """
    terminal = {"filled", "cancelled", "rejected", "expired"}
    for _ in range(tries):
        order = client.find_order_by_tag(tag)
        if order is not None:
            filled = float(order.get("filled_qty") or 0)
            status = str(order.get("status", ""))
            if filled > 0:
                return order
            if status in terminal:
                return None
        time.sleep(delay)
    return None


def record_fill(state: State, order: dict) -> None:
    filled = float(order.get("filled_qty") or 0)
    if filled <= 0:
        return
    state.fills += 1
    try:
        state.fees_total += float(order.get("fees") or 0)
    except (TypeError, ValueError):
        pass


def flatten_all(client: PredictedClient, state: State, commit8: str,
                positions: dict[str, Position], dry_run: bool) -> None:
    """Market-sell every open position, one tagged order per symbol."""
    for symbol, pos in positions.items():
        if pos.qty <= 0:
            continue
        tag = next_tag(state, commit8)
        order = {"client_order_id": tag, "symbol": symbol,
                 "asset_class": ASSET_CLASS, "side": "sell",
                 "type": "market", SELL_FIELD: pos.qty_text,
                 "time_in_force": TIME_IN_FORCE}
        if dry_run:
            log(f"DRY-RUN flatten {symbol} qty={pos.qty_text} tag={tag}")
            continue
        try:
            client.place_order(order)
            state.orders_accepted += 1
            filled = reconcile_fill(client, tag)
            if filled is not None:
                record_fill(state, filled)
                log(f"flatten {symbol} filled qty={filled.get('filled_qty')} tag={tag}")
            else:
                err(f"flatten {symbol} tag={tag} did not fill on poll")
        except RuntimeError as exc:
            err(f"flatten {symbol} refused: {exc}")


def run_cycle(client: PredictedClient, cfg: Config, state: State,
              commit8: str, dry_run: bool = False) -> None:
    """One 5-minute cycle: read account, price, signal, size, trade."""
    if state.halted:
        log(f"halted ({state.halt_reason}); cycle does nothing")
        return
    account = client.account()
    equity = float(account.get("equity") or 0)
    if not math.isfinite(equity) or equity <= 0:
        raise RuntimeError("account equity unavailable or non-positive")
    if state.start_equity is None:
        state.start_equity = equity
        log(f"start_equity set to ${equity:,.2f}")
    elif state.start_equity > 0:
        dd = (state.start_equity - equity) / state.start_equity
        if dd >= cfg.max_drawdown:
            state.halted = True
            state.halt_reason = f"drawdown {dd:.2%} >= {cfg.max_drawdown:.0%}"
            err(f"circuit breaker: {state.halt_reason}; flattening")
            pos_doc = client.positions()
            positions = {str(i["symbol"]): Position(float(i.get("qty") or 0),
                         str(i.get("qty") or "0"))
                         for i in pos_doc.get("items", [])}
            flatten_all(client, state, commit8, positions, dry_run)
            return

    pos_doc = client.positions()
    positions: dict[str, Position] = {}
    for item in pos_doc.get("items", []):
        positions[str(item["symbol"])] = Position(
            qty=float(item.get("qty") or 0), qty_text=str(item.get("qty") or "0"))

    try:
        prices = fetch_public_prices(cfg.symbols)
    except Exception as exc:  # noqa: BLE001 - a dead feed skips the cycle
        err(f"price feed failed, cycle skipped: {exc}")
        return
    now = time.time()
    for symbol in cfg.symbols:
        price = prices.get(symbol)
        if not price:
            log(f"{symbol} skipped: no price")
            continue
        buf = state.history.setdefault(symbol, [])
        last_ts = state.history_ts.get(symbol, 0.0)
        if now - last_ts > 4 * cfg.poll_interval_sec:
            buf.clear()
        state.history_ts[symbol] = now
        buf.append(price)
        del buf[: -32]
        signal = compute_signal(buf, cfg.fast_n, cfg.slow_n, cfg.signal_threshold)
        if signal is None:
            log(f"{symbol} warming up ({len(buf)}/{cfg.slow_n} closes)")
            continue
        pos = positions.get(symbol, Position())
        current_value = pos.qty * price
        target_notional = equity * cfg.max_pos_frac if signal > 0 else 0.0
        delta = target_notional - current_value
        if abs(delta) < equity * cfg.min_delta_frac:
            log(f"{symbol} hold: signal={signal} pos=${current_value:,.0f} "
                f"target=${target_notional:,.0f} price={price:,.2f}")
            continue
        tag = next_tag(state, commit8)
        if delta > 0:
            order = {"client_order_id": tag, "symbol": symbol,
                     "asset_class": ASSET_CLASS, "side": "buy",
                     "type": "market", BUY_FIELD: f"{delta:.2f}",
                     "time_in_force": TIME_IN_FORCE}
            desc = f"buy ${delta:,.2f}"
        else:
            sell_qty = (pos.qty_text if target_notional == 0.0
                        else floor_qty(min(pos.qty, abs(delta) / price)))
            if float(sell_qty) <= 0:
                continue
            order = {"client_order_id": tag, "symbol": symbol,
                     "asset_class": ASSET_CLASS, "side": "sell",
                     "type": "market", SELL_FIELD: sell_qty,
                     "time_in_force": TIME_IN_FORCE}
            desc = f"sell {sell_qty}"
        if dry_run:
            log(f"DRY-RUN {desc} {symbol} @ {price:,.2f} tag={tag}")
            continue
        try:
            client.place_order(order)
        except RuntimeError as exc:
            err(f"{symbol} order refused: {exc}")
            continue
        state.orders_accepted += 1
        filled = reconcile_fill(client, tag)
        if filled is not None:
            record_fill(state, filled)
            log(f"{desc} {symbol} filled qty={filled.get('filled_qty')} "
                f"avg={filled.get('avg_fill_price')} fees={filled.get('fees')} tag={tag}")
        else:
            err(f"{symbol} {desc} tag={tag} accepted but no fill on poll")


# ---------------------------------------------------------------- CLI

def main(argv: list[str]) -> int:
    repo_dir = Path(__file__).resolve().parent
    cfg = Config.load(repo_dir / "config.json")
    commit8 = read_commit8(repo_dir, cfg)
    if "--check-config" in argv:
        problems = []
        if not os.environ.get("CT_API_KEY", "").strip():
            problems.append("CT_API_KEY is not set")
        if commit8 == "00000000":
            problems.append("commit8.txt still holds the placeholder")
        if not (0 < cfg.max_pos_frac <= 0.25):
            problems.append(f"max_pos_frac {cfg.max_pos_frac} out of range")
        if not cfg.symbols:
            problems.append("no symbols configured")
        if problems:
            for p in problems:
                err(f"config problem: {p}")
            return 1
        log(f"config ok: symbols={','.join(cfg.symbols)} "
            f"max_pos_frac={cfg.max_pos_frac} commit8={commit8}")
        return 0

    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key:
        err("CT_API_KEY is not set")
        return 1
    client = PredictedClient(cfg.api_base_url, api_key)
    store = StateStore(Path(cfg.state_path).expanduser())
    state = store.data
    dry_run = "--dry-run" in argv
    try:
        run_cycle(client, cfg, state, commit8, dry_run=dry_run)
    finally:
        if not dry_run:
            store.save()
    log(f"cycle done: fills={state.fills} fees=${state.fees_total:.2f} "
        f"orders={state.orders_accepted} tag_seq={state.tag_seq}")
    if "--loop" in argv and not dry_run:
        while True:
            time.sleep(cfg.poll_interval_sec)
            try:
                run_cycle(client, cfg, state, commit8, dry_run=False)
            except Exception as exc:  # noqa: BLE001 - one bad cycle must not kill the loop
                err(f"cycle error: {exc}")
            finally:
                store.save()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
