# OpenAlgo decision register

This file is the authoritative OpenAlgo decision register. It is version-controlled in this repo. Commit changes only with explicit owner approval.
Rules and schema: Hermes skill `decision-log`. Migrated 2026-12-12 from /home/anand/.hermes/decisions/openalgo.md (copy kept as openalgo.md.pre-migration.bak in that folder).
Owner confirmations recorded on 2026-12-12 establish the current approval status of OA-002 to OA-005.
Original decision dates remain unknown unless independently verified.
Each entry keeps its own evidence references and its separate ASSUMED historical-memory record.

Separate historical accounting document, not part of this register: /home/anand/.hermes/llm-briefs/openalgo-decisions-log.md

Schema per entry: ID; Category (architectural, operational, development, strategy); Status (Proposed, Approved, Rejected, Superseded, Reopened); Date (YYYY-MM-DD or unknown); Decision; Why; Options considered; Owner approval; Evidence and sources (VERIFIED, WORKER-REPORTED, ASSUMED, UNKNOWN); Revisit trigger; Supersedes / superseded-by; Conflicts-with.

Migration note: the five seed entries came only from memory files and skills. Dates are unknown. Old text for Decision, Why and Source is kept unchanged. The old entries listed options without a reason for each one. Per-option reasons were not recorded then, and none are invented here.
Conflict check at migration: no conflicts found between OA-001 to OA-005.

## OA-001
- Category: strategy
- Status: Rejected
- Date: unknown
- Decision: Do not pursue the BreakingTrade strategy.
- Why: no edge found.
- Options considered: adopt, reject (no per-option reason recorded; overall reason: no edge found)
- Owner approval: yes (owner verdict); date unknown; recorded in Hermes memory (MEMORY.md)
- Evidence and sources: Hermes memory (MEMORY.md), owner verdict - ASSUMED (memory file not rechecked at migration; original wording kept)
- Revisit trigger: new backtest evidence of edge
- Supersedes / superseded-by: none
- Conflicts-with: none

## OA-002
- Category: operational
- Status: Approved
- Date: unknown
- Decision: Never restart the OpenAlgo stack from an agent terminal. The owner restarts it with the Windows control script.
- Why: the start command is a blocking supervisor; agent restart is also not authorised.
- Options considered: agent restart, owner restart (agent restart rejected: see Why)
- Owner approval: yes; confirmed 2026-12-12 (see header); original decision date unknown
- Earlier approval record: stated by owner in memory notes, date unknown; recorded in Hermes memory (MEMORY.md) - ASSUMED (memory file not rechecked)
- Evidence and sources: Hermes memory (MEMORY.md); skill orchestrator-policy section 8 - ASSUMED for memory note; section 8 text read 2026-12-12 and states no restart without user approval - VERIFIED
- Revisit trigger: owner changes the policy
- Supersedes / superseded-by: none
- Conflicts-with: none

## OA-003
- Category: development
- Status: Approved
- Date: unknown
- Decision: Never run the full signal_engine or gthread suite unless critical (trading, execution, risk, concurrency code, or before PR/merge). Use targeted tests. A worker names the test files, justifies any full suite and states a time budget.
- Why: owner-mandated testing rule; full runs are slow and use the machine lock.
- Options considered: full suite always, targeted tests by default (full suite always: rejected, see Why)
- Owner approval: yes; confirmed 2026-12-12 (see header); original decision date unknown
- Earlier approval record: stated by owner in memory notes, date unknown; recorded in Hermes memory (MEMORY.md) - ASSUMED (memory file not rechecked)
- Evidence and sources: Hermes memory (MEMORY.md); skill anything-else pitfalls - ASSUMED (not rechecked at migration)
- Revisit trigger: owner changes the rule
- Supersedes / superseded-by: none
- Conflicts-with: none

## OA-004
- Category: operational
- Status: Approved
- Date: unknown
- Decision: All commits and pushes require explicit owner approval. Changes affecting trading behaviour or execution semantics require approval before each individual change.
- Why: owner authority; approval to implement is not approval to commit.
- Options considered: implicit approval with implementation approval (rejected, see Why)
- Owner approval: yes; confirmed 2026-12-12 (see header); original decision date unknown
- Earlier approval record: stated by owner in memory notes, date unknown; recorded in Hermes memory (USER.md) - ASSUMED (memory file not rechecked)
- Evidence and sources: Hermes memory (USER.md); skill orchestrator-policy section 8 - ASSUMED for memory note; section 8 text read 2026-12-12 - VERIFIED
- Revisit trigger: The owner changes the approval policy, or the owner grants a task-scoped commit authorisation. A task-scoped exception needs explicit owner authorisation, covers only the named task, does not authorise any push, and does not authorise unrelated trading-behaviour or execution-semantics changes.
- Supersedes / superseded-by: none
- Conflicts-with: none

## OA-005
- Category: development
- Status: Approved
- Date: unknown
- Decision: Read signal_engine/.env with dotenv_values. Never source it.
- Why: the file has CRLF line endings.
- Options considered: source in shell, dotenv_values (source in shell rejected, see Why)
- Owner approval: yes; confirmed 2026-12-12 (see header); original decision date unknown
- Earlier approval record: stated by owner in memory notes, date unknown; recorded in Hermes memory (MEMORY.md) - ASSUMED (memory file not rechecked)
- Evidence and sources: Hermes memory (MEMORY.md) - ASSUMED (not rechecked at migration)
- Revisit trigger: file line endings change
- Supersedes / superseded-by: none
- Conflicts-with: none
