# Repo And Product Structure Audit

Status: open
Scope: packaging, layout, entrypoints, tests, docs, deployment
Source: multi-agent audit, 2026-07-01

## Summary

The repository is initialized, but it is not yet a clean official project. It is a local runnable workspace with wrappers, runtime state in the repo tree, incomplete packaging, and legacy modules mixed with current arena code.

## Findings

1. Package metadata is incomplete.
   File: `pyproject.toml`
   Risk: no build backend, no package discovery, no declared runtime dependencies, no console scripts.

2. Imports are not package-relative.
   Files: `src/polybot/*.py`
   Risk: `PYTHONPATH=src python -c "import polybot.strategy_arena"` fails because modules import siblings as top-level modules.

3. Root entrypoints are compatibility wrappers.
   Files: `dashboard.py`, `unified_runner.py`, `bot.py`, `runner_supervisor.py`
   Risk: official execution depends on `sys.path` mutation and `runpy`, not package entrypoints.

4. Runtime state is mixed into the repo root.
   Files: `src/polybot/config.py`
   Risk: clean clones and local runtime data are not clearly separated.

5. Runtime roots conflict.
   Files: `src/polybot/config.py`, `src/polybot/strategy_presets.py`, `src/polybot/israel_monitor.py`
   Risk: state may be written under both repo root and `src/polybot`.

6. Tests are just beginning.
   Files: `tests/`
   Risk: repo has no declared pytest dependency and not enough lifecycle/pricing/filter tests.

7. README is local-machine oriented.
   Files: `README.md`, `docs/developer-onramp.md`
   Risk: a clean clone cannot be run using only declared project metadata.

8. Service setup is machine-specific.
   File: `setup_service.sh`
   Risk: hardcoded `/root/polymarket-bot`, root user assumptions, and local network details are unsuitable as official defaults.

9. Legacy/live modules need disposition.
   Files: `src/polybot/bot.py`, `src/polybot/scalp_executor.py`, `src/polybot/paper_executor.py`, `src/polybot/btc_paper_adapter.py`, `src/polybot/israel_monitor.py`, `src/polybot/polymarket_intl.py`
   Risk: unsupported modules look first-class.

## Recommended Repo Shape

```text
polymarket-bot/
├── README.md
├── REPO_STATUS.md
├── pyproject.toml
├── .env.example
├── docs/
│   ├── onboarding.md
│   ├── operations.md
│   ├── architecture.md
│   ├── safety.md
│   └── audits/
├── packaging/
│   └── systemd/
├── scripts/
│   ├── dev-check.sh
│   ├── smoke-dashboard.sh
│   └── clean-runtime.sh
├── src/polybot/
│   ├── cli.py
│   ├── runtime.py
│   ├── dashboard.py
│   ├── runner_supervisor.py
│   ├── unified_runner.py
│   ├── scanner.py
│   ├── signals.py
│   ├── strategy_arena.py
│   ├── strategy_learner.py
│   ├── pulse_tuner.py
│   └── legacy/
└── tests/
```

## Required Follow-Up

- Convert imports to package-relative imports.
- Add a build backend and dependencies to `pyproject.toml`.
- Add console scripts.
- Move runtime paths into a runtime bootstrap module.
- Move or archive legacy modules.
- Replace machine-specific service script with example packaging.
