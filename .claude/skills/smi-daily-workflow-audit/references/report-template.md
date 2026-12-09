# Report template

Reply in chat in this order; a worker also saves the same text to
`~/.hermes/trackers/daily-workflow-audit/reports/<day>.md` (`<day>-dryrun.md` for dry-run). Words:
sandbox or analyzer mode, never "paper trading"; no emojis; no secrets (mask values). Every claim
quotes a worker's command output, a file row or a log line.

```
# Daily workflow audit, <day> (<weekday>), run at <HH:MM IST>, mode <full|dry-run|verify|ids>

## At a glance
(5 lines max: verdict; net sandbox P&L if known; anything open or unprotected; the one thing to do
before the next open, or "nothing needs attention". No ids, file names or jargon.)

## Stage scorecard
| Stage | Result (PASS / PASS-WITH-ACCEPTABLE-WARNINGS / FAIL) | Failed rows |
|---|---|---|
| OPEN | ... | O-row ids with one-line evidence |
| AFTER-OPEN | ... | A-row ids |
| CLOSE | ... | C-row ids |

## Findings
| id / signature | class (ERROR, WARNING-ACTIONABLE, WARNING-ACCEPTABLE over max, TEST-ARTIFACT) | stage | count | root cause (one line) | action | status before -> after | commit |
(one row per finding or batch; tracker ids named, not re-described; new findings say `add` or `seen`)

## Fixes committed
| SHA (from git log) | files | tests as run (exact passed/failed) | check re-run (before -> after quote) | reviewer |

## Fixes proposed, owner approval needed
| id | old behaviour | new behaviour | why | risk |
(trading behaviour, strategy config, frozen-strategy logic, broker code, core, schema, cron, real-data repair)

## Improvements
Implemented (stage, change, SHA) / Proposed (stage, change, effort, why not done now). Ranked.

## Verified and closed
(verify mode only: id, the session/evidence quoted, `verified` or reopened)

## Deferred (with reason)
| id | reason (priority, needs approval, blocked, time budget, unchanged since <date>) | who decides |

## Remaining HIGH risks
## Acceptable-warnings changes
(rows added, re-verified, removed; evidence; or "None.")

## Skill/doc-only changes (not committed)
(paths under .claude/skills edited this run, or "None.")

## User action required
- Restart to load committed fixes: `.\openalgoctl.ps1 restart` (nothing a fix changed is running until then)
- Approvals needed (list), crontab/Windows task lines to apply (exact line), ops scripts edited (path), or "None."

## HUMAN
(layman summary so far: everyday words, no jargon, file names, hashes or test counts; 4-8 short bullets.)

## LLM
(copy-ready, self-contained fenced text block for the external reviewer, with these fixed sub-headings:)
```text
Context
Verified facts
Constraints and decisions already made
Questions for the reviewer
Inputs requested
Approvals or decisions to validate
Requests
Attachments to share
```

## In plain words
(4-8 sentences for a trader: what the system did today, and what it made or lost after charges on
a Rs 1,00,000 sandbox account, for example "On a Rs 1,00,000 sandbox account the day made about
Rs 6,300 after charges; two positions had no stop for 20 minutes because ...".)

## Bottom Line
(plain English, 3-5 bullets or under 100 words: effect on trading, signals, sandbox and live;
decisions needed; next steps; risk level: harmless / operational / trading. No hashes, file names or
test counts.)
```

Also include, after the table sections when relevant: unchanged bugs skipped (ids only), duplicates
and related (suspected or confirmed), worker/model route per fix, time used against the budget.

## Owner QA checklist (per run; carried over from the Phase 1 checklist, refreshed)

- [ ] Ran after 15:36 with close-day finished, or said clearly why read-only
- [ ] Every stage row is PASS, PASS-AW or FAIL with quoted evidence; none UNKNOWN passed as PASS
- [ ] Every ERROR/WARNING line classified; nothing added to the acceptable list without evidence
- [ ] No bug closed without verification; `show` history of each touched bug has only legal transitions
- [ ] Each commit is atomic, explicit paths, no `git add -A`, other sessions' dirty files untouched
- [ ] Test files named, counts exactly as run; full suite only with a stated reason
- [ ] No restart, push, merge, rebase; `git --no-optional-locks log` shows only this run's commits
- [ ] Close-day status and logs unaffected by the audit
- [ ] Unchanged bugs not re-investigated; new bugs have evidence, not suspicions
- [ ] Time used vs the 3 hour budget; deferred list explicit
- [ ] Report saved under `~/.hermes/trackers/daily-workflow-audit/reports/`, `state/last-run.json` updated (not in dry-run)
