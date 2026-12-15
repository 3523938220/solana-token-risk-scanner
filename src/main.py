#!/usr/bin/env python3
"""
Solana Token Risk Scanner — Apify Actor.

Scans DEX pools (default: Solana) via the keyless GeckoTerminal public API
(CoinGecko's onchain data), scores each pool 0-100, grades risk
LOW/MEDIUM/HIGH/EXTREME, attaches explainable reasons + alerts, and pushes
one flat dataset item per pool (ideal for Apify pay-per-result pricing).

Adapted from the local GeckoScout agent
(~/workspace/superteam/coingecko-agent/agent.py): same scoring weights and
alert rules, repackaged as a schedulable / API-callable Actor.

Modes
-----
* Apify cloud / `apify run`: detected via APIFY_IS_AT_HOME or
  APIFY_LOCAL_STORAGE_DIR env vars -> uses the Apify Python SDK
  (Actor.get_input / push_data / set_value). Pay-per-result billing is
  automatic per dataset item, so this code intentionally does NOT call
  Actor.charge() (that is only for custom pay-per-event events).
* Plain local: `python3 -m src --input sample_input.json`
  Reads a JSON input file, writes dataset items to
  storage/datasets/default/*.json and a summary to
  storage/key_value_stores/default/OUTPUT.json. No SDK, no key, no card.

Data: GeckoTerminal public API (keyless). Optional CoinGecko Demo key may be
passed as input `coingeckoApiKey` for SOL/BTC market context only; it is
never logged. Research tool only — not financial advice, never trades.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

GECKOTERMINAL_BASE = "https://api.geckoterminal.com/api/v2"
COINGECKO_BASE = "https://api.coingecko.com/api/v3"
USER_AGENT = "SolanaTokenRiskScanner/1.0 (Apify Actor; GeckoTerminal public API)"
NETWORKS = ("solana", "eth", "base", "bsc", "arbitrum", "polygon_pos")
SOURCES = ("trending_pools", "new_pools", "pools")
RISK_LEVELS = ("LOW", "MEDIUM", "HIGH", "EXTREME")
PAGE_SIZE = 20  # GeckoTerminal list endpoints return up to 20 pools/page


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class Pool:
    name: str
    address: str = ""
    dex: str = ""
    price_usd: float = 0.0
    change_m5: float = 0.0
    change_h1: float = 0.0
    change_h24: float = 0.0
    volume_h24_usd: float = 0.0
    liquidity_usd: float = 0.0
    fdv_usd: float = 0.0
    buys_h24: int = 0
    sells_h24: int = 0
    pool_age_hours: float | None = None
    source: str = "geckoterminal"

    @property
    def symbol(self) -> str:
        return self.name.split("/")[0].strip() or self.name

    @property
    def volume_liquidity_ratio(self) -> float:
        return self.volume_h24_usd / self.liquidity_usd if self.liquidity_usd > 0 else 0.0

    @property
    def buy_ratio(self) -> float:
        total = self.buys_h24 + self.sells_h24
        return self.buys_h24 / total if total else 0.5

    @property
    def fdv_liquidity_ratio(self) -> float:
        return self.fdv_usd / self.liquidity_usd if self.liquidity_usd > 0 and self.fdv_usd else 0.0


@dataclass
class Alert:
    level: str  # WATCH | WARNING | CRITICAL
    code: str
    message: str


@dataclass
class Analysis:
    pool: Pool
    score: float
    risk: str
    verdict: str
    reasons: list[str] = field(default_factory=list)
    alerts: list[Alert] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Input handling
# --------------------------------------------------------------------------- #
def normalise_input(raw: dict | None) -> dict:
    """Validate/clamp user input; unknown keys are ignored, bad values fall back."""
    raw = raw or {}
    network = str(raw.get("network") or "solana").strip().lower()
    if network not in NETWORKS:
        network = "solana"
    source = str(raw.get("source") or "trending_pools").strip().lower()
    if source not in SOURCES:
        source = "trending_pools"

    def _num(key, default, lo, hi):
        try:
            return max(lo, min(hi, float(raw.get(key, default))))
        except (TypeError, ValueError):
            return float(default)

    risks = raw.get("riskLevels") or list(RISK_LEVELS)
    risks = [str(r).upper() for r in risks if str(r).upper() in RISK_LEVELS] or list(RISK_LEVELS)
    return {
        "network": network,
        "source": source,
        "maxResults": int(_num("maxResults", 20, 1, 100)),
        "minScore": _num("minScore", 0, 0, 100),
        "minLiquidityUsd": _num("minLiquidityUsd", 0, 0, 1e12),
        "riskLevels": risks,
        "searchQuery": str(raw.get("searchQuery") or "").strip(),
        "demoMode": bool(raw.get("demoMode", False)),
        "includeMarketContext": bool(raw.get("includeMarketContext", True)),
        # Optional free CoinGecko Demo key (market context only). Never logged.
        "coingeckoApiKey": str(raw.get("coingeckoApiKey") or "").strip(),
    }


# --------------------------------------------------------------------------- #
# HTTP (stdlib only, polite, 429-aware with one retry)
# --------------------------------------------------------------------------- #
def http_get_json(url: str, headers: dict | None = None, timeout: int = 20,
                  retries: int = 1) -> dict:
    req = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": USER_AGENT, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 429 and retries > 0:
            time.sleep(15)  # keyless tier is ~5 calls/min per IP; back off once
            return http_get_json(url, headers=headers, timeout=timeout, retries=retries - 1)
        raise RuntimeError(
            f"HTTP {e.code} from {urllib.parse.urlparse(url).netloc}"
            + (" (rate-limited; wait a minute or lower maxResults)" if e.code == 429 else "")
        ) from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise RuntimeError(f"Network error reaching {urllib.parse.urlparse(url).netloc}: {e}") from e


def _f(value, default: float = 0.0) -> float:
    try:
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def parse_geckoterminal(payload: dict) -> list[Pool]:
    pools: list[Pool] = []
    now = datetime.now(timezone.utc)
    for item in payload.get("data", []) or []:
        a = item.get("attributes", {}) or {}
        change = a.get("price_change_percentage", {}) or {}
        volume = a.get("volume_usd", {}) or {}
        txns = ((a.get("transactions", {}) or {}).get("h24", {}) or {})
        age_hours = None
        created = a.get("pool_created_at")
        if created:
            try:
                dt = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
                age_hours = max(0.0, (now - dt).total_seconds() / 3600)
            except ValueError:
                pass
        rel = item.get("relationships", {}) or {}
        dex = ((rel.get("dex", {}) or {}).get("data", {}) or {}).get("id", "")
        pools.append(Pool(
            name=a.get("name") or "UNKNOWN",
            address=a.get("address") or "",
            dex=dex,
            price_usd=_f(a.get("base_token_price_usd")),
            change_m5=_f(change.get("m5")),
            change_h1=_f(change.get("h1")),
            change_h24=_f(change.get("h24")),
            volume_h24_usd=_f(volume.get("h24")),
            liquidity_usd=_f(a.get("reserve_in_usd")),
            fdv_usd=_f(a.get("fdv_usd")),
            buys_h24=int(_f(txns.get("buys"))),
            sells_h24=int(_f(txns.get("sells"))),
            pool_age_hours=age_hours,
        ))
    return pools


def fetch_pools(network: str, source: str, max_results: int) -> list[Pool]:
    """Page through GeckoTerminal until max_results pools (max 5 pages)."""
    pools: list[Pool] = []
    pages = max(1, math.ceil(max_results / PAGE_SIZE))
    for page in range(1, pages + 1):
        if page > 1:
            time.sleep(13)  # stay polite on the keyless ~5 calls/min budget
        url = f"{GECKOTERMINAL_BASE}/networks/{network}/{source}?page={page}"
        batch = parse_geckoterminal(http_get_json(url))
        if not batch:
            break
        pools.extend(batch)
        if len(pools) >= max_results:
            break
    # de-dupe by address/name, keep first, then cap
    seen, uniq = set(), []
    for p in pools:
        key = p.address or p.name
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    return uniq[:max_results]


def fetch_market_context(api_key: str) -> dict:
    qs = urllib.parse.urlencode({
        "ids": "solana,bitcoin", "vs_currencies": "usd",
        "include_24hr_change": "true", "include_market_cap": "true",
    })
    headers = {"x-cg-demo-api-key": api_key} if api_key else {}
    return http_get_json(f"{COINGECKO_BASE}/simple/price?{qs}", headers=headers)


# --------------------------------------------------------------------------- #
# Simulated dataset (demoMode; invented numbers, always labelled)
# --------------------------------------------------------------------------- #
def demo_pools() -> list[Pool]:
    rows = [
        ("SOL / USDC",   172.40,     0.2,   1.1,   4.8,  95_000_000, 48_000_000, 88_000_000_000, 18200, 16900, 9000),
        ("JUP / SOL",      0.612,    0.6,   3.4,  12.6,   8_400_000,  3_900_000,  1_700_000_000,  5400,  4100, 7200),
        ("BONK / SOL",   0.0000214,  1.8,   6.2,  21.5,  12_600_000,  2_800_000,  1_500_000_000,  9800,  7600, 8000),
        ("WIF / SOL",      1.184,   -1.2,  -4.5, -18.9,   6_100_000,  1_950_000,  1_180_000_000,  3200,  5900, 6500),
        ("MOONCAT / SOL",  0.00418,  9.6,  48.0, 212.0,   1_850_000,    118_000,     41_800_000,  6400,  2900, 5.5),
        ("RUGPULL / SOL",  0.000913, -14.0, -62.0, -91.0,    640_000,     21_000,      9_130_000,   410,  3900, 26),
    ]
    return [Pool(name=n, address=f"demo-{i:02d}", dex="raydium (simulated)",
                 price_usd=p, change_m5=m5, change_h1=h1, change_h24=h24,
                 volume_h24_usd=v, liquidity_usd=liq, fdv_usd=fdv,
                 buys_h24=b, sells_h24=s, pool_age_hours=age, source="simulated")
            for i, (n, p, m5, h1, h24, v, liq, fdv, b, s, age) in enumerate(rows)]


def demo_market_context() -> dict:
    return {"solana": {"usd": 172.40, "usd_24h_change": 4.8, "usd_market_cap": 88_000_000_000},
            "bitcoin": {"usd": 97_250, "usd_24h_change": 1.9, "usd_market_cap": 1_920_000_000_000},
            "_simulated": True}


# --------------------------------------------------------------------------- #
# Scoring (momentum 30 + liquidity 25 + activity 20 + buy pressure 15
#          + valuation sanity 10; risk graded separately)
# --------------------------------------------------------------------------- #
def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def analyse(pool: Pool) -> Analysis:
    reasons: list[str] = []
    alerts: list[Alert] = []

    momentum = _clamp(12 + pool.change_h1 * 0.9 + pool.change_h24 * 0.18, 0, 30)
    if pool.change_h1 > 25:
        momentum -= 6
        alerts.append(Alert("WARNING", "PARABOLIC",
                            f"1h +{pool.change_h1:.0f}% — parabolic move, late-entry / dump risk"))
    if pool.change_h1 < -15 or pool.change_h24 < -40:
        alerts.append(Alert("CRITICAL", "DUMP",
                            f"Sharp drop (1h {pool.change_h1:+.0f}%, 24h {pool.change_h24:+.0f}%)"))
    if 2 <= pool.change_h1 <= 15 and pool.change_h24 > 0:
        reasons.append(f"healthy momentum (1h {pool.change_h1:+.1f}%, 24h {pool.change_h24:+.1f}%)")

    liq_score = _clamp((math.log10(pool.liquidity_usd) - 3.4) * 7.2, 0, 25) \
        if pool.liquidity_usd > 0 else 0
    if pool.liquidity_usd < 30_000:
        alerts.append(Alert("CRITICAL", "LOW_LIQUIDITY",
                            f"Liquidity only ${pool.liquidity_usd:,.0f} — slippage / rug risk, exit may be impossible"))
    elif pool.liquidity_usd < 150_000:
        alerts.append(Alert("WARNING", "THIN_LIQUIDITY",
                            f"Thin liquidity ${pool.liquidity_usd:,.0f} — size positions carefully"))
    else:
        reasons.append(f"deep liquidity ${pool.liquidity_usd:,.0f}")

    vlr = pool.volume_liquidity_ratio
    activity = _clamp(vlr * 5.0, 0, 20)
    if vlr > 6:
        alerts.append(Alert("WATCH", "VOLUME_SPIKE",
                            f"24h volume is {vlr:.1f}x liquidity — unusual turnover, check for wash trading / news"))
    elif vlr >= 0.8:
        reasons.append(f"active trading (volume/liquidity {vlr:.1f}x)")

    buy_score = _clamp((pool.buy_ratio - 0.35) / 0.4, 0, 1) * 15
    if pool.buy_ratio < 0.38 and (pool.buys_h24 + pool.sells_h24) > 200:
        alerts.append(Alert("WARNING", "SELL_PRESSURE",
                            f"Sellers dominate: {pool.sells_h24:,} sells vs {pool.buys_h24:,} buys (24h)"))
    elif pool.buy_ratio > 0.58:
        reasons.append(f"buyers in control ({pool.buy_ratio:.0%} of 24h trades are buys)")

    fdr = pool.fdv_liquidity_ratio
    valuation = 10.0 if fdr == 0 else _clamp(10 - math.log10(max(fdr, 1)) * 3.2, 0, 10)
    if pool.liquidity_usd >= 1_000_000:
        valuation = max(valuation, 6.0)
    if fdr > 250 and pool.liquidity_usd < 1_000_000:
        alerts.append(Alert("WARNING", "FDV_FRAGILE",
                            f"FDV is {fdr:,.0f}x pool liquidity — tiny sell flow can crater price"))

    if pool.pool_age_hours is not None and pool.pool_age_hours < 24:
        alerts.append(Alert("WARNING", "NEW_POOL",
                            f"Pool is only {pool.pool_age_hours:.1f}h old — unproven, highest rug-risk window"))

    raw = momentum + liq_score + activity + buy_score + valuation
    penalty = sum(8 if a.level == "CRITICAL" else 3 if a.level == "WARNING" else 0 for a in alerts)
    score = round(_clamp(raw - penalty, 0, 100), 1)

    critical = sum(1 for a in alerts if a.level == "CRITICAL")
    warnings = sum(1 for a in alerts if a.level == "WARNING")
    if critical >= 2 or (critical and score < 35):
        risk = "EXTREME"
    elif critical or warnings >= 2:
        risk = "HIGH"
    elif warnings == 1 or score < 50:
        risk = "MEDIUM"
    else:
        risk = "LOW"

    if risk in ("EXTREME", "HIGH") and score < 45:
        verdict = "AVOID — risk outweighs signal"
    elif score >= 70 and risk in ("LOW", "MEDIUM"):
        verdict = "STRONG — worth a closer look"
    elif score >= 55:
        verdict = "WATCH — decent signal, confirm before acting"
    elif score >= 40:
        verdict = "NEUTRAL — no clear edge"
    else:
        verdict = "WEAK — poor momentum/liquidity profile"
    if not reasons:
        reasons.append("no strong positive signals detected")
    return Analysis(pool=pool, score=score, risk=risk, verdict=verdict,
                    reasons=reasons, alerts=alerts)


def apply_filters(results: list[Analysis], cfg: dict) -> list[Analysis]:
    q = cfg["searchQuery"].lower()
    out = []
    for a in results:
        if a.score < cfg["minScore"]:
            continue
        if a.pool.liquidity_usd < cfg["minLiquidityUsd"]:
            continue
        if a.risk not in cfg["riskLevels"]:
            continue
        if q and q not in a.pool.name.lower() and q not in a.pool.address.lower():
            continue
        out.append(a)
    return out


# --------------------------------------------------------------------------- #
# Output shaping (one flat dataset item per pool = one pay-per-result unit)
# --------------------------------------------------------------------------- #
def to_dataset_item(a: Analysis, rank: int, cfg: dict, scanned_at: str) -> dict:
    p = a.pool
    return {
        "rank": rank,
        "symbol": p.symbol,
        "poolName": p.name,
        "poolAddress": p.address,
        "dex": p.dex,
        "network": cfg["network"],
        "source": cfg["source"],
        "priceUsd": p.price_usd,
        "priceChangeM5Pct": round(p.change_m5, 2),
        "priceChangeH1Pct": round(p.change_h1, 2),
        "priceChangeH24Pct": round(p.change_h24, 2),
        "volumeH24Usd": round(p.volume_h24_usd, 2),
        "liquidityUsd": round(p.liquidity_usd, 2),
        "fdvUsd": round(p.fdv_usd, 2),
        "buysH24": p.buys_h24,
        "sellsH24": p.sells_h24,
        "buyRatioH24": round(p.buy_ratio, 4),
        "volumeLiquidityRatio": round(p.volume_liquidity_ratio, 4),
        "poolAgeHours": round(p.pool_age_hours, 2) if p.pool_age_hours is not None else None,
        "score": a.score,
        "risk": a.risk,
        "verdict": a.verdict,
        "reasons": a.reasons,
        "alertCodes": [al.code for al in a.alerts],
        "alerts": [asdict(al) for al in a.alerts],
        "geckoterminalUrl": (f"https://www.geckoterminal.com/{cfg['network']}/pools/{p.address}"
                             if p.address and not p.address.startswith("demo-") else None),
        "scannedAt": scanned_at,
        "dataSource": "GeckoTerminal (CoinGecko onchain) public API",
        "isSimulated": p.source == "simulated",
    }


def build_summary(items: list[dict], cfg: dict, context: dict, mode: str) -> dict:
    by_risk = {r: sum(1 for i in items if i["risk"] == r) for r in RISK_LEVELS}
    return {
        "scannedAt": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "network": cfg["network"],
        "source": cfg["source"],
        "resultCount": len(items),
        "byRisk": by_risk,
        "alertCount": sum(len(i["alerts"]) for i in items),
        "topPool": ({"symbol": items[0]["symbol"], "score": items[0]["score"],
                     "risk": items[0]["risk"]} if items else None),
        "marketContext": context,
        "disclaimer": "Research tool only — not financial advice. Data: GeckoTerminal/CoinGecko.",
    }


def run_scan(cfg: dict) -> tuple[list[dict], dict]:
    """Core scan shared by Apify and local modes. Returns (items, summary)."""
    if cfg["demoMode"]:
        pools = demo_pools()[: cfg["maxResults"]]
        context = demo_market_context() if cfg["includeMarketContext"] else {}
        mode = "SIMULATED (demoMode — invented numbers, not real prices)"
    else:
        pools = fetch_pools(cfg["network"], cfg["source"], cfg["maxResults"])
        mode = "LIVE keyless (GeckoTerminal public API)"
        context = {}
        if cfg["includeMarketContext"]:
            try:
                context = fetch_market_context(cfg["coingeckoApiKey"])
            except RuntimeError as e:
                print(f"[warn] market context unavailable: {e}", file=sys.stderr)
    results = sorted((analyse(p) for p in pools), key=lambda a: a.score, reverse=True)
    results = apply_filters(results, cfg)
    scanned_at = datetime.now(timezone.utc).isoformat()
    items = [to_dataset_item(a, i, cfg, scanned_at) for i, a in enumerate(results, 1)]
    return items, build_summary(items, cfg, context, mode)


# --------------------------------------------------------------------------- #
# Entry points
# --------------------------------------------------------------------------- #
async def main() -> None:
    """Apify entry point (also works locally if the SDK + storage env exist)."""
    from apify import Actor  # imported lazily so plain-local runs need no SDK

    async with Actor:
        cfg = normalise_input(await Actor.get_input())
        Actor.log.info(f"Scanning {cfg['network']}/{cfg['source']} "
                       f"maxResults={cfg['maxResults']} demoMode={cfg['demoMode']}")
        items, summary = run_scan(cfg)
        for item in items:
            await Actor.push_data(item)  # pay-per-result: billed per dataset item
        await Actor.set_value("OUTPUT", summary)
        Actor.log.info(f"Done: {summary['resultCount']} pools, "
                       f"byRisk={summary['byRisk']}, alerts={summary['alertCount']}")


def local_main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Solana Token Risk Scanner (local mode, no SDK/key)")
    ap.add_argument("--input", default="sample_input.json", help="JSON input file")
    ap.add_argument("--output-dir", default="storage", help="local storage dir (Apify layout)")
    args = ap.parse_args(argv)

    raw = {}
    input_path = Path(args.input)
    if input_path.exists():
        raw = json.loads(input_path.read_text(encoding="utf-8"))
    cfg = normalise_input(raw)
    try:
        items, summary = run_scan(cfg)
    except RuntimeError as e:
        print(f"[error] {e}\nTip: retry later, or set demoMode=true in the input.", file=sys.stderr)
        return 1

    dataset_dir = Path(args.output_dir) / "datasets" / "default"
    kv_dir = Path(args.output_dir) / "key_value_stores" / "default"
    dataset_dir.mkdir(parents=True, exist_ok=True)
    kv_dir.mkdir(parents=True, exist_ok=True)
    for old in dataset_dir.glob("*.json"):
        old.unlink()
    for i, item in enumerate(items, 1):
        (dataset_dir / f"{i:09d}.json").write_text(
            json.dumps(item, indent=2, ensure_ascii=False), encoding="utf-8")
    (kv_dir / "OUTPUT.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")

    print(json.dumps(summary, indent=2, ensure_ascii=False))
    for item in items:
        print(f"#{item['rank']} {item['poolName']} score={item['score']} risk={item['risk']} "
              f"alerts={','.join(item['alertCodes']) or '-'}")
    print(f"[saved] {len(items)} dataset items -> {dataset_dir}/ ; summary -> {kv_dir}/OUTPUT.json")
    return 0


if __name__ == "__main__":
    if os.environ.get("APIFY_IS_AT_HOME") or os.environ.get("APIFY_LOCAL_STORAGE_DIR"):
        asyncio.run(main())
    else:
        raise SystemExit(local_main())
