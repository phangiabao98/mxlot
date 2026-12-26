---
name: tradingview-symbol
description: Select the mxlot reference TradingView symbol for commodity analysis when the request does not specify a feed or contract.
---

# Select a commodity reference symbol

Choose the reference symbol before submitting a Data request. Different feeds for the same commodity can report different prices. Keep analytics and historical comparisons on the same feed.

| Commodity | Reference symbol | Use |
| --- | --- | --- |
| Silver (bạc, XAG) | [`CAPITALCOM:XAGUSD`](https://www.tradingview.com/chart/?symbol=CAPITALCOM%3AXAGUSD) | Capital.com Silver / U.S. Dollar series for general silver price analysis. Not a dated silver futures contract or an exchange settlement price. |

Use the reference only when the request names the commodity without specifying a feed, exchange, or contract. If the request pins an exact symbol, keep it. If it specifies an exchange or contract expiry but no symbol, resolve that instrument instead of applying the commodity default.

**Stop if the commodity has no defined reference symbol.** When the request needs a commodity reference price and the commodity is not listed above, ask the user which exact `PROVIDER:SYMBOL` to use. Wait for their answer before submitting a Data request, fetching prices, or continuing the analysis. Do not guess a symbol or use a substitute feed while waiting.

Pass the exact `PROVIDER:SYMBOL` as `symbol` in the Data request. Keep that symbol as the source label in analysis. Do not splice in prices from another feed if history is missing.
