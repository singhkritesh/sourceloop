# Does stating competing offers move the price?

Replay-mode negotiations on synthetic data, seeds [42, 43, 44], 36 runs, each run twice (without and with the statement). Rule-based moves; a live model may react differently. Prices are synthetic.

| Runs | Count | A statement was made | Deal without | Deal with | Price change per unit | Mean saving (currency) |
|---|---|---|---|---|---|---|
| All runs | 36 | 86% | 92% | 92% | -0.152 | +125.797 |
| Runs where a rival was cheaper | 28 | 100% | 100% | 100% | -0.179 | +148.261 |

Every supplier price stayed at or above that supplier's own floor: yes. Runs where a different supplier won once the statement was made: 0.

## How to read this

- The statement is weak on purpose: closed signals and a rounded band, never a name or an exact price. A supplier that hears a clear gap against a rival (5% or more) moves its planned counter one step towards the buyer, still above its own floor.
- The effect is small in this rule-based setting: the price per unit moves by about a tenth of a percent and deals are not lost. That is a measurement of THESE rules on synthetic data. A live model may react more, less or differently, and real suppliers will.
- Regenerate with `python -m sourceloop.eval.leverage`.


## The supplier's side

A supplier may state its own position too, once per finalist before the first round (same `workflow.leverage` switch). Signals are closed and carry no numbers: `CAPACITY_TIGHT` (the order is at least half of the supplier's capacity), `FASTER_THAN_ASKED` (it can deliver at least a week faster than the buyer asked) and `STRONG_RECORD` (delivery-delay probability of 5% or less). The orchestrator builds the statement from the supplier's own facts, checks it again with `verify_supplier` and records `supplier_leverage_stated` before delivering it; a claim the facts do not support is recorded as `supplier_leverage_blocked` and never sent. A supplier has no view across projects, so it never speaks about other buyers. The buyer's agent reads the verified signals: with two or more it moves its counter towards the supplier (its split counter first), always under its own ceiling.
