# Skills Index

This file lists the skills that help run and build OpenAlgo and signal_engine.
A skill is a SKILL.md file with steps for one job. Load it when the "When to run" line fits.

How skills are found:
- Repo skills are in /home/anand/github/openalgo/.claude/skills. Hermes reads them through skills.external_dirs.
- Hermes-only skills are copies in ~/.hermes/skills (not in the repo). Claude Code does not load them.
- Source column: "repo" = in .claude/skills. "hermes-only" = in ~/.hermes/skills only.

## Daily routine

| Skill | Source | When to run |
|---|---|---|
| open-day | repo | Start of day (/open-day). Read the 09:12 readiness and 09:27 liveness checks. |
| data-check | repo | Check market-data coverage, freshness and quality against the NSE calendar. Read-only. |
| execution-health | repo | Check one day of order rejections, timeouts, EXIT UNCERTAIN and positionbook failures. Read-only. |
| eod | repo | Run or investigate the signal_engine end-of-day review. Find the cause of each FAILED check. |
| close-day | repo | End of day (/close-day). Check after-market jobs, P&L, risk, bugs, data and tomorrow readiness. |
| daily-paper-review | repo | End of day (/daily-paper-review). Full analysis of how every sandbox strategy performed that day. Read-only. |
| daily-workflow-audit | repo | End of day (/daily-workflow-audit, alias /bug-triage). Audit the open, after-open and close stages, classify errors and warnings, find root causes, fix and commit. Run after close-day finishes. |

Daily order of use: in the morning run open-day. After 16:28 (when close-day and its retry have finished) run daily-paper-review, then daily-workflow-audit. Use strategy-performance-analyst for trends. On Friday the weekly report is added.

## Strategy performance and experiments

| Skill | Source | When to run |
|---|---|---|
| strategy-performance-analyst | repo | Compare paper and live strategies. Find which ones improve or get worse. |
| paper-strategy-evaluator | repo | Monthly paper experiment evaluation. Compare experiment against control. Read-only. |
| status-report | repo | Get a read-only status of a workstream or the project: done, in progress, blocked. |
| signal-engine-backtest | repo | Before you change the backtest system. Shows the flow from adapter to registry and the rules to keep. |
| openalgo-signal-engine-backtest | hermes-only | Reason about backtest assumptions or data. |

## Defects and fixes

| Skill | Source | When to run |
|---|---|---|
| bug-tracker | repo | Record, fix, verify and close each defect in signal_engine/bugs/bugs.json. |
| resolve | repo | Work one tracker issue to closed (/resolve, /resolve BUG-00N, /resolve verify). |
| fd-audit | repo | After a change that touches DB, WebSockets, threads, subprocesses, files or sockets. Finds leaks. |
| security-audit | repo | Monthly security audit, or before a release. Makes a dated xlsx report. |
| verify | repo | Before you claim a bug is fixed or a control holds. Also check that a test guards the fix. |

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

(signal-engine-backtest is also a map skill. It is listed once, under Strategy performance and experiments.)

## Other

| Skill | Source | When to run |
|---|---|---|
| ai-model-workflow | repo | Before a non-trivial task or subagent spawn. Choose the least costly capable model. |
| openalgo-codebase-guide | repo | Answer "how does X work" and "where is Y" questions about OpenAlgo and signal_engine. |
| openalgo-hermes-adapter | hermes-only | Follow a Claude Code skill or CLAUDE.md in Hermes. Maps tools, models and hooks. |

## Maintenance

- When a skill is created, renamed, merged or deleted (repo or Hermes), update this file in the same task.
- Also update this file when the purpose of a skill changes.
- The table must match the repo skill folders. Check with:
  `ls /home/anand/github/openalgo/.claude/skills`

Last updated: 2026-12-02
