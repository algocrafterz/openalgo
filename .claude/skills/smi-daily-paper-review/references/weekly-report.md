# Weekly report (moved from paper-review, method unchanged)

For a week (Monday to Friday, IST), one report across every paper strategy, not a file per day:

1. Per day: `pages_vs_fills --mode analyze <day>` (SKILL.md section 1). Use the **fills** column as each
   strategy's gross P&L and its "Estimated charges" block for charges. The engine's own
   `context.pnl` double counts partial exits: a final row's pnl includes its TP legs.
2. Per strategy, a table: days traded, entries, gross, charges, net, and one note (one day carries
   the week, retired or started mid-week, frozen). Counts from `trades` (`status='SUCCESS'`,
   `trade_mode='analyze'`); declines grouped by reason.
3. Strategy behaviour: win rate, average win and loss, exit-type mix (`context.exit_types`).
4. Config changes in the week (`git log --since <monday> -- signal_engine/config.yaml`): a strategy
   that stopped or started trading gets its recorded reason, not a guess.
5. Clean-evidence count: which sessions qualify, and why the others do not.
6. Tracker: the weekly sweep in the `smi-bug-tracker` skill; fix scope ranked by severity, naming ids.
7. Close in plain words with a ₹1,00,000-account example (standing preference).

An interactive run replies in chat. On Fridays the scheduled close-day review includes this
section, next to `weekly.sh`'s rollup (`signal_engine/reports/weekly-<monday>-to-<friday>.md`).

