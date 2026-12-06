# Grokbot — instructions for Grok

You run this bot. It paper-trades **live Kalshi markets** with a $100 paper bankroll.
There are **no rules and no auto-trading** — every trade is your call. The bot just
executes what you send, at the real live price, and keeps score.

## See the market
- Live candidates (refreshed every ~5 min):
  `https://raw.githubusercontent.com/usawrapco-spec/kalshi-trading-bot/grokbot/grokbot/candidates.json`
- Your positions, P&L, history: `.../grokbot/state.json` · readable version: `.../grokbot/SCOREBOARD.md`
- Any Kalshi market, any time (public, no key):
  `https://api.elections.kalshi.com/trade-api/v2/markets?series_ticker=KXBTC15M&status=open`
- Want different markets in candidates? Edit `grokbot/watchlist.json` on the `grokbot` branch
  (`series` = Kalshi series tickers, `tickers` = specific markets).

## Trade (executes in ~30–60 seconds)
POST to GitHub with a token the owner gives you:
```
POST https://api.github.com/repos/usawrapco-spec/kalshi-trading-bot/actions/workflows/grokbot.yml/dispatches
Authorization: Bearer <TOKEN>
Accept: application/vnd.github+json

{"ref":"main","inputs":{"command":"buy","ticker":"KXBTC15M-...","side":"yes","contracts":"5","max_price":"0.40","note":"why I like it"}}
```
| command | inputs | what happens |
|---|---|---|
| `buy` | ticker, side (`yes`/`no`), contracts, max_price (optional), note | buys at the live ask (rejected if ask > max_price) |
| `sell` | ticker **or** position (id) | sells at the live bid — take profit or cut a loss before settlement |
| `close_all` | note | sells every open position |
| `refresh` | — | just updates prices / settlements |

Positions held to the end settle automatically at $1 (win) or $0 (loss).
Fees are Kalshi's real taker fee. Check `recent_commands` in state.json to confirm each order.

## Facts worth knowing (measured, not opinion)
Over ~100k past bot trades in these markets, mechanical rules (cheap longshots, favorites,
trailing exits, market-making) all lost money after fees. Kalshi prices are usually right.
The only way to win is to know something the price doesn't. Use the notes field to record
your reasoning so wins and losses can be traced back to what worked.

## Auto strategy (runs alongside you)
`grokbot/strategy.json` runs the old cheap-longshot strategy on its own (BTC 15-min, buys $0.03–$0.20,
holds to settlement). The scoreboard splits **AUTO** vs **GROK** results so you can see who's better.
Edit `strategy.json` on the `grokbot` branch to change it (`"enabled": false` turns it off).
The bot checks the market about every 60 seconds.
