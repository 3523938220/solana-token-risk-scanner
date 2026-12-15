# Solana Token Risk Scanner — DEX Pool Scores & Rug Alerts

**Know which Solana pools are strong, which are dangerous, and exactly why — in one API call.**

This Actor scans trending or brand-new Solana DEX pools (Raydium, Orca, Meteora, PumpSwap and more, via GeckoTerminal — CoinGecko's onchain data) and returns one structured dataset item per pool with:

- **Score 0–100** — momentum (30) + liquidity depth (25) + trading activity (20) + buy pressure (15) + valuation sanity (10), minus alert penalties. Fully explainable, never a black box.
- **Risk grade** — `LOW / MEDIUM / HIGH / EXTREME`, graded separately so a hot-but-dangerous pool can score high *and* carry a `HIGH` flag.
- **Alerts** — `DUMP`, `LOW_LIQUIDITY` (rug / no-exit risk), `PARABOLIC`, `THIN_LIQUIDITY`, `SELL_PRESSURE`, `FDV_FRAGILE`, `NEW_POOL`, `VOLUME_SPIKE`.
- **Reasons** — plain-English positives behind every score.
- Raw market fields: price, 5m/1h/24h change, 24h volume, liquidity (reserve), FDV, buys/sells, buy ratio, pool age, DEX, pool address, GeckoTerminal link.
- A run **summary** (`OUTPUT` record): counts by risk, alert total, top pool, and SOL/BTC market context.

## Who is it for?

- **Traders / researchers** screening new Solana launches before aping in.
- **Alert builders** — schedule it every 5–15 minutes, filter `riskLevels: ["HIGH","EXTREME"]`, and pipe results to Telegram/Discord via webhook.
- **AI agents & pipelines** — flat JSON rows, stable field names, pay-per-result pricing. Feed the dataset straight into an LLM brief or a spreadsheet.
- **Watchlist screening** — use `searchQuery` + `minLiquidityUsd` / `minScore` to keep only pools that pass your rules.

## Input

| Field | Default | What it does |
|---|---|---|
| `network` | `solana` | `solana` (primary), `eth`, `base`, `bsc`, `arbitrum`, `polygon_pos` |
| `source` | `trending_pools` | `trending_pools`, `new_pools` (new launches), or `pools` (top by volume) |
| `maxResults` | `20` | Pools to return, 1–100. One dataset item per pool. |
| `minScore` | `0` | Drop pools scoring below this |
| `minLiquidityUsd` | `0` | Drop pools with liquidity below this (USD), e.g. `150000` |
| `riskLevels` | all | Keep only these risk grades, e.g. `["HIGH","EXTREME"]` for a danger feed |
| `searchQuery` | `""` | Keep pools whose name/symbol/address contains this text, e.g. `BONK` |
| `includeMarketContext` | `true` | Add SOL/BTC context to the `OUTPUT` summary |
| `demoMode` | `false` | Clearly-labelled simulated data for pipeline testing |
| `coingeckoApiKey` | — | Optional free CoinGecko Demo key (market context only; scan is keyless) |

Example — danger-only feed of new launches:

```json
{
  "network": "solana",
  "source": "new_pools",
  "maxResults": 40,
  "riskLevels": ["HIGH", "EXTREME"],
  "minLiquidityUsd": 10000
}
```

## Output (one item per pool)

```json
{
  "rank": 1,
  "symbol": "BONK",
  "poolName": "BONK / SOL",
  "poolAddress": "…",
  "dex": "raydium",
  "network": "solana",
  "priceUsd": 0.0000214,
  "priceChangeH1Pct": 6.2,
  "priceChangeH24Pct": 21.5,
  "volumeH24Usd": 12600000,
  "liquidityUsd": 2800000,
  "fdvUsd": 1500000000,
  "buysH24": 9800,
  "sellsH24": 7600,
  "buyRatioH24": 0.5632,
  "poolAgeHours": 8000,
  "score": 77.0,
  "risk": "LOW",
  "verdict": "STRONG — worth a closer look",
  "reasons": ["healthy momentum (1h +6.2%, 24h +21.5%)", "deep liquidity $2,800,000"],
  "alertCodes": [],
  "alerts": [],
  "geckoterminalUrl": "https://www.geckoterminal.com/solana/pools/…",
  "scannedAt": "2026-12-14T09:00:00+00:00",
  "dataSource": "GeckoTerminal (CoinGecko onchain) public API",
  "isSimulated": false
}
```

## How the score works

| Component | Weight | Signal |
|---|---|---|
| Momentum | 30 | 1h + 24h price change; parabolic blow-offs (>+25%/1h) penalised |
| Liquidity depth | 25 | Log-scale reserve in USD |
| Activity | 20 | 24h volume ÷ liquidity turnover |
| Buy pressure | 15 | Buys ÷ (buys + sells), 24h |
| Valuation sanity | 10 | FDV vs pool liquidity (flagged only when liquidity is thin) |

`WARNING` alerts deduct 3 points, `CRITICAL` alerts deduct 8.

## Pricing

Pay-per-result: you pay only for pools actually returned after your filters. A default 20-pool scan costs a few cents; filtering harder costs less. Set `maxResults` and filters to control spend exactly.

## Notes & limits

- Data comes from the GeckoTerminal public API (CoinGecko onchain data). Public rate limits apply — very large `maxResults` values run slower by design (the Actor throttles politely instead of hammering the API).
- Scores are heuristics over public market data. **This is a research tool, not financial advice.** It never connects a wallet and never trades. Always DYOR before acting on any pool, especially `NEW_POOL` / `HIGH` / `EXTREME` ones.
- `demoMode` numbers are invented for testing and are labelled `isSimulated: true` on every item.
