# 🌙 Night Shift: an AI on-call engineer that fixes production while you sleep

When a live app crashes, Night Shift detects the error and scrubs customer data out of the logs. It then reproduces the bug with a failing test and writes a fix inside a disposable sandbox. Next it **proves** the fix by replaying the exact crashing request (HTTP 500 → 200), and asks a human to approve. Only then does it deploy, health-check the live app and write the incident report. A 3am outage becomes a one-tap approval.

![Night Shift resolving a real incident](docs/screenshots/05_resolved.png)

**Measured on real runs** (Dec 19, 2026), with Daytona sandboxes, an open-source model on Nosana and a live LLM:
- **39 s** from crash to approval card
- **67 s** from crash to fixed in production, with the human approval included
- **18 private values** removed before any data left the machine (3 names, 3 emails, 3 phones, 9 home-folder paths)

## How we used each sponsor

| Sponsor | Role in Night Shift | What it actually does (code) |
|---|---|---|
| **Daytona** | The operating room: every experiment runs in a sandbox, never on prod | Each incident gets a fresh sandbox. Night Shift clones the repo and syncs any live files that differ from Git (by sha256). It installs requirements, runs the baseline suite, runs the model's regression test (it must **fail**), then the fix attempts. It replays the exact crashing request with FastAPI's TestClient and re-verifies the locked test's hash before every run. The sandbox is deleted at the end. Sandbox setup runs **in parallel** with log scrubbing (≈9 s). Supports Daytona SDK 2.x `v2` and `v0` APIs. See [`sandbox.py`](night_shift/sandbox.py) and `step_sandbox`, `step_reproduce`, `step_fix_and_prove`, `replay_in_sandbox` in [`agent.py`](night_shift/agent.py). |
| **Qwen** | The engineer, plus the privacy model | It has four jobs: write a failing regression test, write the fix (whole files, never fragile diffs), review the patch, and write the incident report. Each answer is strict JSON, with real pytest output fed back for up to 3 attempts. The client adapts to the endpoint's `response_format`, `enable_thinking` and `max_tokens` support. **Qwen Cloud** is the default brain (`LLM_PROVIDER=qwen`). The recorded runs used Claude as a drop-in while our Qwen Cloud key was being activated, with the same prompts and contracts. **Qwen 3.5 (open weights)** also ran on Nosana as the privacy model in those runs. See [`llm.py`](night_shift/llm.py). |
| **Nosana** | The privacy officer: an open-source model on decentralized GPUs | Customer logs are summarized by `qwen3.5:9b`, which we host ourselves on a Nosana RTX 4090, instead of being sent to a closed third-party API. It only ever sees logs that were already regex- and key-redacted locally. It double-checks for leftover personal data and produces the incident summary. A keep-warm ping keeps the model on the GPU. If Nosana is down, the LLM takes over, labelled "fallback". An exact-value guard then strips any known customer value from **every** outbound prompt. See [`scrubber.py`](night_shift/scrubber.py) and `keep_nosana_warm` in [`main.py`](night_shift/main.py). |
| **Alook** | The war room: where humans and agents decide together | `notify_team()` sends every incident to the dashboard approval card **and** to the team's Alook room. Alook puts the coding agents a team already runs (Claude Code, Codex) into shared rooms, so Night Shift writes approval requests and resolutions to `alook_outbox/`. The room's agent posts them, then relays a human's `approve <id>` / `reject <id>` back to Night Shift's API. Playbook: [`docs/ALOOK_AGENT.md`](docs/ALOOK_AGENT.md); code: [`notifier.py`](night_shift/notifier.py). Status: outbox and playbook are built; the in-room relay hasn't been tested live yet, and Alook has no public API for posting to a room. |

## The pipeline

```mermaid
flowchart LR
  A[Live app crashes] --> B[Detect<br/>log watcher, dedup by signature]
  B --> C[Scrub<br/>regex + Nosana open model]
  B --> D[Daytona sandbox<br/>clone, install, baseline tests]
  C --> E[Reproduce<br/>failing regression test, sha256-locked]
  D --> E
  E --> F[Fix<br/>up to 3 attempts, all tests green]
  F --> G[Prove<br/>replay exact crash: 500 to 200]
  G --> H[Review<br/>second model reviews the diff]
  H --> I{Human approval<br/>dashboard + Alook room}
  I -->|approve| J[Deploy with backup<br/>live health check, auto-rollback]
  I -->|reject| K[Nothing changes]
  J --> L[Incident report]
```

## Guardrails (enforced in code, covered by tests)

- **The live app only changes after a human approves.** `deploy_files()` refuses to write without an `approve` decision.
- **All experiments run in Daytona.** The live folder is written only by deploy and rollback.
- **Only scrubbed data leaves the machine:** three layers (local redaction, then Nosana, then an exact-value guard).
- **The agent can't cheat.** The regression test is hashed once it fails correctly and re-verified before every run. Patches touching tests, `conftest.py` or pytest config are rejected.
- **Retry limits:** 2 tries to reproduce and 3 fix attempts. After that the incident is marked **Needs a human**, with everything found so far.
- **One-click rollback.** Every deploy is backed up, and a failed health check rolls back automatically.

**Tests:** 30 offline unit tests for the safety-critical parts ([`tests/`](tests/test_night_shift.py)) plus 13 for the demo app. Run `python -m pytest tests -q`.

| Privacy scrub (before / after) | Approval card |
|---|---|
| ![scrub](docs/screenshots/01_scrub.png) | ![approval](docs/screenshots/04_approval.png) |

## Run it

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # add DAYTONA_API_KEY, QWEN_* (or ANTHROPIC_API_KEY), NOSANA_*
cd kopi_shop && uvicorn app:app --port 8001 --reload     # terminal 1: the demo app
uvicorn night_shift.main:app --port 8000                 # terminal 2: Night Shift (from the repo root)
python -m night_shift.preflight                          # checks every sponsor connection
```

Open http://localhost:8001 and press **💥 Break it**, then watch http://localhost:8000. **🔄 Reset demo** puts the bug back.

`kopi_shop/` is the demo app with a planted bug, and `night_shift/` is the agent: pipeline in `agent.py`, sandbox, scrubber, LLM client, notifier and dashboard.

MIT licensed.
