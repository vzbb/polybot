# Repository Status: NEEDS SERIOUS HELP

This repository is now treated as a quarantined strategy lab, not production trading software.

## Current Classification

- Status: `NEEDS SERIOUS HELP`
- Mode: dry-run arena and forensic strategy research
- Production readiness: no
- Live-money readiness: no

## Why It Is Quarantined

The system has accumulated multiple generations of behavior:

- early single-controller dry-run learner
- arena simulator with 13 profile variants
- dashboard and runtime control layer
- scanner/tape/archive experiments
- shared learner and era-memory experiments
- older scalp/live bot modules

Those layers still share names, files, state, and assumptions. The fixed-hold clock issue is proof that legacy primitives can survive inside newer architecture and create misleading strategy behavior.

## Immediate Engineering Priorities

1. Remove or isolate legacy primitives that conflict with arena behavior.
2. Prove every exit uses executable side-correct pricing.
3. Separate controller learner state from arena state.
4. Add regression tests for position lifecycle invariants.
5. Move runtime data, wallet material, and generated artifacts fully outside source control.
6. Decide whether old live/scalp modules are archived, rewritten, or deleted.

## Active Audits

- `docs/audits/timing-exit-audit.md`
- `docs/audits/signal-gating-audit.md`
- `docs/audits/state-data-hygiene-audit.md`
- `docs/audits/repo-product-structure-audit.md`
- `docs/legacy-primitive-audit.md`

## Current Intended Repo Shape

```text
.
├── README.md
├── REPO_STATUS.md
├── pyproject.toml
├── docs/
│   ├── audits/
│   ├── developer-onramp.md
│   ├── instruction-manual.md
│   ├── legacy-primitive-audit.md
│   ├── llm-pilot-feasibility.md
│   └── strategy-architecture.md
├── src/polybot/
│   ├── dashboard.py
│   ├── scanner.py
│   ├── signals.py
│   ├── strategy_arena.py
│   ├── strategy_learner.py
│   └── ...
├── tests/
├── scripts/
├── tests/
└── packaging/
```

Ignored local runtime directories such as `logs/`, `sessions/`, `signals_out/`, `trade_commands/`, `data/`, and `backups/` may exist in a developer workspace, but they are not official source-tree content.

## Security Note

Wallet/private-key files must never be committed. Any private key printed in terminal output or chat should be treated as compromised and rotated before real-money use.

## Definition Of Recovery

This repo graduates out of quarantine only when:

- lifecycle tests cover entry, review, profit-taking, stop-loss, and stale-position handling;
- audit docs have owners or resolved dispositions;
- the dashboard distinguishes runtime facts from rendered subsets;
- historical contaminated data is excluded or clearly labeled;
- a developer can run tests and a dry-run episode from a clean clone without hidden local files.
