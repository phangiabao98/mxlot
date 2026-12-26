# mxlot investment philosophy

**Consider opening positions only in the direction of the major trend.** The trend on the daily chart determines which trade direction is allowed. The probabilities of reaching price levels over the next few sessions help assess the opportunity and risk in that direction. Short-term probabilities cannot override the direction set by the major trend.

These are design requirements for ML and Portfolio, not current runtime behavior. The [current ML Agent](../../config/agents/ml.md) returns only a next-session forecast fixture. That forecast is not enough to apply this philosophy to an entry decision.

## TREND: Identify the major trend

The ML Agent forecasts the prevailing trend on the daily chart for a move lasting about **20 to 50 trading sessions**. This range describes the move to identify. It does not prescribe the number of input candles or the horizon for reaching price levels.

| ML Agent conclusion | What Portfolio can consider |
| --- | --- |
| Uptrend | Open or increase long positions only. |
| Downtrend | Open or increase short positions only. |
| Sideways | Do not open or increase positions. The first version does not trade sideways ranges. |
| Insufficient evidence | Do not open or increase positions. Do not use the sideways label in place of an inconclusive forecast. |

This rule applies to new exposure. Reducing or closing an existing position does not count as opening a position against the trend. When reversing a position, the new position must still follow the table above.

## MOVE: Forecast the probability of reaching price levels

At the forecast cutoff, `as_of`, the ML Agent identifies a reference price and one level on each side. The forecast specifies a horizon of **3 to 5 trading sessions** and answers two questions:

1. What is the probability that the price **reaches or exceeds the upper level** at least once after `as_of` and by the end of the horizon?
2. What is the probability that the price **reaches or falls below the lower level** at least once in the same horizon?

For example, if silver is at **40 USD per ounce** and the horizon is **5 sessions**, the forecast gives separate probabilities of reaching **41 USD per ounce** and **39 USD per ounce**. These levels illustrate the questions. Their distance from the reference price is not a default.

The price can reach both levels or neither. Do not subtract one probability from 100% to derive the other. This forecast does not predict which level the price will reach first or where the price will close at the end of the horizon.

## ENTRY: Use forecasts in entry decisions

- The ML Agent supplies the trend and both probabilities. It does not decide whether to enter a trade. The trend and price-level forecasts must agree on the instrument, data cutoff, and reference price source. The forecast must be traceable to its data and model version.
- Portfolio checks the trade direction first. It then uses both probabilities and the risk and portfolio checks to assess a trade in the allowed direction. If the major trend is up but short-term downside risk is high, Portfolio can skip the long entry. It cannot open a short instead.
- Do not open or increase a position if either forecast is missing, the data is invalid, or the forecast fails validated reliability criteria. A valid forecast is necessary but does not authorize a trade.

## EVAL: Validate models before use

Evaluate trend classification and price-level probabilities on out-of-sample data in chronological order. At each `as_of`, use only data available at that time. Do not let the future observations used to label training examples extend into the evaluation window. For each price level, check whether observed hit rates match the forecast probabilities.

The ML design will define how to label trends, select price levels and horizons, handle missing data, calibrate probabilities, and set thresholds for withholding a forecast. The Portfolio design will define entry thresholds and how to apply risk checks. This philosophy does not prescribe a model, numerical thresholds, or position sizes.

When changing these rules, run the [audit-investment-philosophy skill](../../.agents/skills/audit-investment-philosophy/SKILL.md) as part of the same change.
