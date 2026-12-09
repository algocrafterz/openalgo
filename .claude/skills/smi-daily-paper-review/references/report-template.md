# Per-strategy review file

Path: `signal_engine/docs/paper-monitoring/<DAY>-<STRATEGY>.md`. One file per strategy, plain text headings, no emojis, no unicode in log lines. The chat reply carries sections 1 to 16 of SKILL.md; this file keeps the original paper-review layout, extended.

```
<STRATEGY> paper run review, <DAY> (IST)

At a glance             max 5 lines for a trader
Scope and status        read-only, data cut-off time, sources, engine version/fingerprint, universe,
                        frozen status (memory search) and own session count, clean-evidence verdict and why
1. Trades and signals   one line per signal: bar, symbol, side, entry/sl/tp, outcome (dispatched / declined reason /
                        skipped gate), fill, slip (bps and R), qty, entry and exit time IST, exit reason
                        closed-trade P&L (INR and R), open positions, strategy total (fills, charges, net)
                        recompute vs pages_vs_fills vs pages ledger (exact numbers), signal funnel
                        today vs recent-5 vs all-time (labels), exit-type mix, time and symbol concentration,
                        best/worst trade driver check (EVIDENCE / HYPOTHESIS)
2. Execution issues     EXECUTION-n (SEVERITY). cause, evidence, impact, tracker id; risk usage vs config risk:
3. Logic review         BUG-n (SEVERITY). verified evidence, scale, candidate fix, approval needed
                        spec checks that came out clean; not checked
4. Tuning ideas         TUNING-IDEA-n (area only, sample size, overfit risk, frozen check)
5. Cross-strategy       same-symbol overlaps, correlation of the day, concentration (market regime: not available if no source)
Limitations             sandbox feed fills, estimated charges, small samples
Summary in plain words  4-8 sentences for a trader with no coding background, Rs 1,00,000 account example
HUMAN                   layman summary so far; 4-8 short bullets; no jargon or file names
LLM                     copy-ready self-contained block for the external reviewer
Bottom Line             3-5 bullets or under 100 words; no hashes, file names or test counts
```

The existing 2026-12-02 files in that folder follow this layout (ORB is a good example).
