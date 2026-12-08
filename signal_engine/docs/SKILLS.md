# Skills Index

This file lists the skills that help run and build OpenAlgo and signal_engine.
A skill is a SKILL.md file with steps for one job. Load it when the "When to run" line fits.

How skills are found:
- Repo skills are in /home/anand/github/openalgo/.claude/skills. Hermes reads them through skills.external_dirs.
- Hermes-only skills are copies in ~/.hermes/skills (not in the repo). Claude Code does not load them.
- Source column: "repo" = in .claude/skills. "hermes-only" = in ~/.hermes/skills only.

## SMI skills (signal_engine project, prefix smi-)

### Daily routine

| Skill | Source | When to run |
|---|---|---|
| smi-open-day | repo | Morning (/smi-open-day). "Are we ready for the open?" Read the 09:12 readiness and 09:27 liveness checks. Read-only. |
| smi-data-check | repo | On demand. Deep check of Historify coverage, freshness and quality, and broker vs Historify bars. Read-only. (The daily backfill read is part of smi-close-day.) |
| smi-execution-health | repo | One day of execution incidents only: rate-limit rejections, timeouts, EXIT UNCERTAIN, positionbook failures. Read-only. |
| smi-eod | repo | When an eod.sh regression check has FAIL lines to root-cause, or a confirmed engine bug needs a fix with a regression test. Part of the end of day, not the full report. |
| smi-close-day | repo | End of day (/smi-close-day). The one end-of-day report: after-market jobs, system, sandbox P&L, risk, bugs, data, tomorrow. Also the unattended 15:36 review. |
| smi-daily-paper-review | repo | After the close (/smi-daily-paper-review). One-day, per-strategy review of every sandbox strategy, P&L recomputed from fills. Read-only. |
| smi-daily-workflow-audit | repo | After smi-close-day, by hand (/smi-daily-workflow-audit, aliases /bug-triage, /bug-triage-and-resolution). Audit the open, after-open and close stages, classify errors and warnings, fix and commit locally. |

Daily order of use: in the morning run smi-open-day. After the close, smi-close-day (cron runs it at 15:36; run it by hand if it did not). After 16:28 (when close-day and its retry have finished) run smi-daily-paper-review, then smi-daily-workflow-audit. smi-eod, smi-execution-health and smi-data-check are called by smi-close-day or used on demand. smi-strategy-performance-analyst is for trends (weekly or on demand). On Friday the weekly report is added.

### Strategy performance and experiments

| Skill | Source | When to run |
|---|---|---|
| smi-strategy-performance-analyst | repo | Trends over several sessions, paper or live: which strategies improve or get worse. Owns the sample-size and frozen rules. Read-only. |
| smi-paper-strategy-evaluator | repo | Monthly experiment vs control (/smi-paper-strategy-evaluator). Attribution and a record in the IDEA folder. Read-only for trading. |
| smi-status-report | repo | "Status?", "where are we". Read-only status of a workstream or the project: done, in progress, blocked. |
| smi-signal-engine-backtest | repo | Before you change or record a backtest. Map from adapter to registry and the rules to keep. |

### Defects and fixes

| Skill | Source | When to run |
|---|---|---|
| smi-bug-tracker | repo | Record a defect, check what is open, or write the tracker block of the unattended review (signal_engine/bugs/bugs.json). The register only. |
| smi-resolve | repo | Work one tracked issue to closed (/smi-resolve, /smi-resolve BUG-00N, /smi-resolve verify). Edits code. |
| smi-fd-audit | repo | After a change that touches DB, WebSockets, threads, subprocesses, files or sockets. Finds descriptor and memory leaks. |
| smi-security-audit | repo | Monthly security audit, or before a release. Makes a dated xlsx report. Read-only. |
| smi-verify | repo | Before you claim a bug is fixed or a control holds, and to check that a test guards the fix. The rules the audits use. |

## Backtest interpretation (not an smi skill)

| Skill | Source | When to run |
|---|---|---|
| openalgo-signal-engine-backtest | hermes-only | Reason about backtest assumptions or data. |

## Building

| Skill | Source | When to run |
|---|---|---|
| strategy-from-video | repo | Turn a strategy from a video, article or PDF into a tested PineScript. |
| strategy-to-python | repo | Port a strategy from Pine, Lipi or a description to Python for backtest and live. |
| pinescript-strategy | repo | Write or debug a tradeable .pine strategy for the signal_engine pipeline. |
| openscript | repo | Write an OpenScript study or strategy. Install it only after it compiles. |
| lipiscript | repo | Write, review or debug a GoCharting LipiScript indicator or study. |
| chart-indicator | repo | Build a custom indicator for the /trading chart (openalgo-charts). |
| flow-builder | repo | Build, edit or debug an OpenAlgo Flow workflow at /flow. |
| broker-integration | repo | Add a new Indian broker plugin, or change an existing one. |
| python-strategy | repo | Build, port, backtest or debug a Python strategy hosted at /python (stop loss, target, trailing stop, daily loss limit, why it did not trade). |
| react-audit | repo | After any change under frontend/src, before committing frontend work, or when the frontend-react-doctor CI job fails. Runs React Doctor and fixes findings. |

## Running OpenAlgo in Grok Bot

| Skill | Source | When to run |
|---|---|---|
| grokbot-setup | repo | Understand, set up and run OpenAlgo inside Grok Bot (the desktop assistant's Linux box): install, .env, headless start, broker login, weekly upgrade. |

## Planning, release, project map

| Skill | Source | When to run |
|---|---|---|
| grill-me | hermes-only | Before a design or trading change. Interview first. |
| openalgo-feature-planning | hermes-only | Plan an OpenAlgo feature from a spec. |
| openalgo-context-map | hermes-only | Start of OpenAlgo work. Shows which skill or doc to load for each area. |
| openalgo-signal-engine-lifecycle | hermes-only | Change or debug the signal_engine trade flow. |
| openalgo-signal-engine-operations | hermes-only | Touch signal_engine scheduling, runners or ops. |
| openalgo-core-integration-map | hermes-only | A signal_engine issue may involve OpenAlgo core. |
| openalgo-core-modification-guidelines | hermes-only | A signal_engine fix needs an OpenAlgo core change. |
| openalgo-dev-team | hermes-only | Delegate OpenAlgo work to subagents. |
| orchestrator-policy | hermes-only | Start of a main session, or before any task. Main session plans, workers execute. |
| performance-page-metrics | hermes-only | Audit or add Performance page metrics. |
| openalgo-frontend-ops-pages | hermes-only | Edit OpenAlgo pages that show signal_engine data. |
| isolated-commit | repo | Make one owner-approved commit when other sessions have uncommitted work in the tree. |
| version-bump | repo | Release a platform version, or change the pinned openalgo SDK version. |
| fork-branch-governance | hermes-only | Audit or migrate fork branches against upstream. |
| anything-else | hermes-only | When you close a session. Audit unfinished work. |

(smi-signal-engine-backtest is also a map skill. It is listed once, under SMI skills, Strategy performance and experiments.)

## Other

| Skill | Source | When to run |
|---|---|---|
| ai-model-workflow | repo | Before a non-trivial task or subagent spawn. Choose the least costly capable model. |
| openalgo-codebase-guide | repo | Answer "how does X work" and "where is Y" questions about OpenAlgo and signal_engine. |
| openalgo-hermes-adapter | hermes-only | Follow a Claude Code skill or CLAUDE.md in Hermes. Maps tools, models and hooks. |

## Maintenance

- When a skill is created, renamed, merged or deleted (repo or Hermes), update this file in the same task.
- Also update this file when the purpose of a skill changes.
- Skills that belong to the signal_engine module use the prefix smi-. openalgo-* and other skills keep their names.
- The table must match the repo skill folders. Check with:
  `ls /home/anand/github/openalgo/.claude/skills`

Last updated: 2026-12-08 (smi scopes narrowed; grokbot-setup, python-strategy, react-audit added)
