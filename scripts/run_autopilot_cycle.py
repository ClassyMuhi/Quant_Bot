"""
Headless Event-Driven Auto-Pilot Cycle Runner for GitHub Actions.

Runs one (or a short micro-loop of) Auto-Pilot cycle(s) without starting
the Starlette web server:
1. Loads configuration from environment variables (GitHub Repository Variables).
2. Guards against kill-switch, weekends, and NSE market holidays.
3. Fetches fresh live market quotes via yfinance (with parquet fallback).
4. Syncs MegaBull Virtual Paper account if MEGABULL_API_KEY is configured.
5. Executes eligible SL/TP exits, mandatory 3:20 PM IST square-off, and new entries.
6. Persists portfolio state + cycle metadata + GitHub Step Summary.
7. Sends optional Telegram notification on executed trades or exits.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import requests

# Ensure project root is importable
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from paper_trading.autopilot import AutoPilotConfig, IntradayAutoPilot
from paper_trading.portfolio import PaperPortfolio
from pipeline.symbol_universe import SymbolUniverse

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("AutoPilotCycle")

DEFAULT_ACCOUNT_FILE = PROJECT_ROOT / "data" / "paper_trading" / "paper_account.json"
DEFAULT_META_FILE = PROJECT_ROOT / "data" / "paper_trading" / "autopilot_state.json"

# Standard weekday NSE trading holidays (extensible via NSE_HOLIDAYS env var)
DEFAULT_NSE_HOLIDAYS: Set[str] = {
    # 2026
    "2026-01-26",  # Republic Day
    "2026-03-03",  # Holi
    "2026-03-26",  # Shri Ram Navami
    "2026-03-31",  # Mahavir Jayanti
    "2026-04-03",  # Good Friday
    "2026-04-14",  # Dr. B.R. Ambedkar Jayanti
    "2026-05-01",  # Maharashtra Day
    "2026-05-27",  # Bakri Id
    "2026-06-26",  # Muharram
    "2026-09-14",  # Ganesh Chaturthi
    "2026-10-02",  # Mahatma Gandhi Jayanti
    "2026-10-20",  # Dussehra
    "2026-11-09",  # Diwali-Balipratipada
    "2026-11-24",  # Guru Nanak Jayanti
    "2026-12-25",  # Christmas
    # 2027 (common fixed holidays)
    "2027-01-26",  # Republic Day
    "2027-05-01",  # Maharashtra Day
    "2027-10-02",  # Mahatma Gandhi Jayanti
    "2027-12-25",  # Christmas
}

FALLBACK_PRICES: Dict[str, float] = {
    "RELIANCE": 2480.0,
    "TCS": 3520.0,
    "INFY": 1460.0,
    "HDFCBANK": 812.0,
    "MARUTI": 12660.0,
    "ITC": 291.0,
    "HINDUNILVR": 2025.0,
    "LT": 4160.0,
    "SBIN": 780.0,
    "ICICIBANK": 1270.0,
    "WIPRO": 190.0,
    "ONGC": 250.0,
    "TATAMOTORS": 900.0,
    "TATASTEEL": 150.0,
    "BHARTIARTL": 1600.0,
}


def get_ist_now() -> datetime:
    """Returns current datetime in Indian Standard Time (UTC+05:30)."""
    return datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)


def parse_bool_env(name: str, default: bool = False) -> bool:
    """Parses a boolean environment variable safely."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def parse_holidays() -> Set[str]:
    """Combines default NSE holidays with optional NSE_HOLIDAYS CSV env var."""
    holidays = set(DEFAULT_NSE_HOLIDAYS)
    extra = os.getenv("NSE_HOLIDAYS", "").strip()
    if extra:
        for item in extra.split(","):
            d = item.strip()
            if d:
                holidays.add(d)
    return holidays


def check_market_day(ist_now: datetime, holidays: Optional[Set[str]] = None) -> Tuple[bool, str]:
    """
    Returns (is_trading_day, reason) for a given IST datetime.
    """
    if ist_now.weekday() >= 5:
        return False, f"Weekend ({ist_now.strftime('%A')})"

    holiday_set = holidays if holidays is not None else parse_holidays()
    date_str = ist_now.strftime("%Y-%m-%d")
    if date_str in holiday_set:
        return False, f"NSE Holiday ({date_str})"

    return True, "Regular NSE Trading Day"


def build_config_from_env() -> AutoPilotConfig:
    """Builds AutoPilotConfig from environment variables with safe defaults."""
    style = os.getenv("TRADING_STYLE", "INTRADAY").strip().upper()
    if style not in {"INTRADAY", "DELIVERY"}:
        logger.warning("Invalid TRADING_STYLE '%s'. Defaulting to INTRADAY.", style)
        style = "INTRADAY"

    return AutoPilotConfig(
        allocated_capital=float(os.getenv("ALLOCATED_CAPITAL", "100000")),
        frequency_minutes=10,
        start_time_str=os.getenv("START_TIME_IST", "09:30").strip(),
        end_time_str=os.getenv("END_TIME_IST", "14:30").strip(),
        square_off_time_str=os.getenv("SQUARE_OFF_TIME_IST", "15:20").strip(),
        risk_per_trade_pct=float(os.getenv("RISK_PER_TRADE_PCT", "1.5")),
        max_active_positions=int(os.getenv("MAX_ACTIVE_POSITIONS", "3")),
        min_confidence=float(os.getenv("MIN_CONFIDENCE", "0.65")),
        trading_style=style,
    )


def _read_parquet_close(symbol: str) -> Optional[float]:
    """Reads latest closing price from local gold parquet if present."""
    try:
        import duckdb

        path = PROJECT_ROOT / "data" / "gold" / f"{symbol.upper()}.parquet"
        if not path.exists():
            return None
        con = duckdb.connect()
        df = con.execute(
            f"SELECT close FROM read_parquet('{path.as_posix()}') ORDER BY date DESC LIMIT 1"
        ).df()
        con.close()
        if not df.empty:
            val = float(df.iloc[0]["close"])
            if val > 0:
                return round(val, 2)
    except Exception:
        pass
    return None


def fetch_live_quotes(symbols: List[str]) -> Dict[str, float]:
    """
    Fetches fresh intraday prices for NSE symbols via yfinance batch download.
    Falls back to gold parquet close and known defaults per symbol if needed.
    """
    quotes: Dict[str, float] = {}
    if not symbols:
        return quotes

    clean_symbols = [s.upper().replace(".NS", "").strip() for s in symbols]
    yf_tickers = [f"{s}.NS" for s in clean_symbols]

    try:
        import yfinance as yf

        data = yf.download(
            tickers=yf_tickers,
            period="1d",
            interval="5m",
            progress=False,
            group_by="ticker",
            threads=True,
        )
        if data is not None and not data.empty:
            if len(clean_symbols) == 1:
                sym = clean_symbols[0]
                if "Close" in data.columns:
                    closes = data["Close"].dropna()
                    if not closes.empty:
                        quotes[sym] = round(float(closes.iloc[-1]), 2)
            else:
                for sym, ticker in zip(clean_symbols, yf_tickers):
                    try:
                        if ticker in data.columns.get_level_values(0):
                            closes = data[ticker]["Close"].dropna()
                            if not closes.empty:
                                quotes[sym] = round(float(closes.iloc[-1]), 2)
                    except Exception:
                        continue
    except Exception as exc:
        logger.warning("yfinance batch quote fetch failed: %s", exc)

    # Fallback for any symbol missing from live batch
    for sym in clean_symbols:
        if sym not in quotes or quotes[sym] <= 0:
            pq = _read_parquet_close(sym)
            if pq is not None:
                quotes[sym] = pq
            elif sym in FALLBACK_PRICES:
                quotes[sym] = FALLBACK_PRICES[sym]

    logger.info("Loaded quotes for %d/%d symbols.", len(quotes), len(clean_symbols))
    return quotes


def load_meta(meta_file: Path = DEFAULT_META_FILE) -> Dict[str, Any]:
    """Loads persisted Auto-Pilot cycle metadata."""
    if not meta_file.exists():
        return {"total_cycles": 0}
    try:
        return json.loads(meta_file.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Failed to load metadata from %s: %s", meta_file, exc)
        return {"total_cycles": 0}


def save_meta(meta: Dict[str, Any], meta_file: Path = DEFAULT_META_FILE) -> None:
    """Persists Auto-Pilot cycle metadata to JSON."""
    meta_file.parent.mkdir(parents=True, exist_ok=True)
    meta_file.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")


def send_telegram_alert(message: str) -> bool:
    """Sends optional Telegram notification when credentials are configured."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={"chat_id": chat_id, "text": message, "parse_mode": "Markdown"},
            timeout=10,
        )
        return resp.ok
    except Exception as exc:
        logger.warning("Telegram alert failed: %s", exc)
        return False


def write_github_summary(summary_lines: List[str]) -> None:
    """Appends markdown summary to GITHUB_STEP_SUMMARY if running in Actions."""
    summary_path = os.getenv("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    try:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write("\n".join(summary_lines) + "\n")
    except Exception as exc:
        logger.warning("Could not write GITHUB_STEP_SUMMARY: %s", exc)


def run_cycle_once(
    account_file: Path = DEFAULT_ACCOUNT_FILE,
    meta_file: Path = DEFAULT_META_FILE,
    config: Optional[AutoPilotConfig] = None,
    price_fetcher: Optional[Callable[[List[str]], Dict[str, float]]] = None,
    ist_now: Optional[datetime] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """
    Executes a single headless Auto-Pilot cycle and persists updated state.
    """
    now_ist = ist_now or get_ist_now()
    cfg = config or build_config_from_env()
    meta = load_meta(meta_file)

    is_open_day, day_reason = check_market_day(now_ist)
    if not is_open_day and not force:
        logger.info("Skipping cycle: %s", day_reason)
        result = {
            "status": f"SKIPPED_MARKET_CLOSED ({day_reason})",
            "ist_time": now_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
            "trades_placed": 0,
            "actions": [],
        }
        write_github_summary([
            "### ⏭️ Quant_Bot Auto-Pilot Cycle Skipped",
            f"- **Time:** `{result['ist_time']}`",
            f"- **Reason:** {day_reason}",
        ])
        return result

    universe = SymbolUniverse()
    portfolio = PaperPortfolio(account_file=account_file)
    pilot = IntradayAutoPilot(config=cfg, portfolio=portfolio, universe=universe)
    pilot.cycle_count = int(meta.get("total_cycles", 0))

    # Sync live balance/positions from MegaBull if available
    if pilot.gateway.megabull_client is not None:
        try:
            sync_res = pilot.gateway.sync_portfolio_from_megabull()
            logger.info("MegaBull sync result: %s", sync_res)
        except Exception as exc:
            logger.warning("MegaBull sync warning: %s", exc)

    # Fetch live quotes for universe + existing holdings
    symbols = sorted(set(universe.get_symbols()) | set(portfolio.holdings.keys()))
    fetch_fn = price_fetcher or fetch_live_quotes
    quotes = fetch_fn(symbols)
    portfolio.update_market_prices(quotes)

    def lookup(sym: str) -> float:
        clean = sym.upper().replace(".NS", "").strip()
        return quotes.get(clean, FALLBACK_PRICES.get(clean, 1000.0))

    # Execute Auto-Pilot cycle
    res = pilot.execute_cycle(price_lookup_func=lookup)
    res["broker_mode"] = pilot.gateway.mode_label
    res["trading_style"] = cfg.trading_style
    res["cash_balance"] = round(portfolio.cash, 2)
    res["realized_pnl"] = round(portfolio.realized_pnl, 2)
    res["open_positions"] = len(portfolio.holdings)

    # Persist metadata
    meta.update({
        "total_cycles": pilot.cycle_count,
        "last_run_ist": now_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
        "last_status": res.get("status"),
        "last_trading_style": cfg.trading_style,
        "last_trades_placed": res.get("trades_placed", 0),
        "last_actions": res.get("actions", []),
        "cash_balance": res["cash_balance"],
        "realized_pnl": res["realized_pnl"],
        "open_positions": res["open_positions"],
    })
    save_meta(meta, meta_file)

    # Write Actions Summary
    actions_md = (
        "\n".join(f"- {a}" for a in res.get("actions", []))
        if res.get("actions")
        else "- _No orders placed or exited this cycle._"
    )
    write_github_summary([
        f"### 🤖 Quant_Bot Auto-Pilot Cycle #{pilot.cycle_count}",
        f"| Field | Value |",
        f"| :--- | :--- |",
        f"| **Time (IST)** | `{res.get('ist_time')}` |",
        f"| **Status** | `{res.get('status')}` |",
        f"| **Mode** | `{cfg.trading_style}` / `{res['broker_mode']}` |",
        f"| **Trades Placed** | `{res.get('trades_placed', 0)}` |",
        f"| **Open Positions** | `{res['open_positions']}` |",
        f"| **Cash Balance** | `₹{res['cash_balance']:,.2f}` |",
        f"| **Realized P&L** | `₹{res['realized_pnl']:,.2f}` |",
        "",
        "**Actions:**",
        actions_md,
    ])

    # Send Telegram notification only on actionable events
    if res.get("trades_placed", 0) > 0 or res.get("actions"):
        msg = (
            f"*Quant_Bot Cycle #{pilot.cycle_count}* ({cfg.trading_style})\n"
            f"Status: `{res.get('status')}`\n"
            f"Actions:\n" + "\n".join(f"• {a}" for a in res.get("actions", [])) + "\n"
            f"Cash: `₹{res['cash_balance']:,.2f}` | Open: `{res['open_positions']}`"
        )
        send_telegram_alert(msg)

    return res


def main() -> int:
    if not parse_bool_env("AUTOPILOT_ENABLED", default=True):
        logger.info("Kill-switch active: AUTOPILOT_ENABLED is false. Exiting.")
        write_github_summary(["### ⏸️ Quant_Bot Auto-Pilot Paused (`AUTOPILOT_ENABLED=false`)"])
        return 0

    force = parse_bool_env("FORCE_RUN", default=False)
    cycle_seconds = max(0, int(os.getenv("CYCLE_SECONDS", "0")))
    poll_interval = max(15, int(os.getenv("POLL_INTERVAL_SECONDS", "60")))

    if cycle_seconds <= 0:
        res = run_cycle_once(force=force)
        logger.info("Cycle completed: %s", json.dumps(res, ensure_ascii=False))
        return 0

    # Optional micro-loop mode (runs short polling iterations within a single job)
    deadline = time.monotonic() + cycle_seconds
    iteration = 0
    while True:
        iteration += 1
        logger.info("Micro-loop iteration #%d started.", iteration)
        res = run_cycle_once(force=force)
        logger.info("Micro-loop iteration #%d status: %s", iteration, res.get("status"))

        remaining = deadline - time.monotonic()
        if remaining <= poll_interval:
            break
        if str(res.get("status", "")).startswith(("SKIPPED_MARKET_CLOSED", "SQUARED_OFF")):
            break
        time.sleep(poll_interval)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
