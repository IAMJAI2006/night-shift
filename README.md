# 🌙 Night Shift: an AI on-call engineer that fixes your app while you sleep

When the Kopi Shop crashes, Night Shift detects the error and scrubs customer data from the logs (Nosana). It then reproduces the bug with a failing test and writes a fix inside a Daytona sandbox (Qwen). Next it proves the fix by replaying the exact crashing request, and asks a human to approve (Alook + dashboard). Only after approval does it deploy to the live app, health-check it, and write the incident report. A 3am outage becomes a 60-second approval tap.

## File structure

```
night-shift/
├── .env.example            copy to .env
├── requirements.txt        everything for both apps (Python 3.10+)
├── kopi_shop/              THE PATIENT (port 8001), push this to a public GitHub repo
│   ├── app.py              FastAPI app, JSON-lines logs with fake customer data
│   ├── pricing.py          menu + promos (the planted bug lives somewhere in here)
│   ├── static/index.html   the shop page with 💥 Break it and 🔄 Reset demo
│   ├── tests/              13 passing tests that don't cover the bug
│   ├── original/           pristine copies used by Reset demo
│   └── requirements.txt    installed inside the Daytona sandbox
├── night_shift/            THE AGENT (port 8000)
│   ├── main.py             dashboard server + API
│   ├── agent.py            the 10-step pipeline, deploy, rollback, safety rules
│   ├── watcher.py          tails logs/shop.log every 2 s
│   ├── scrubber.py         regex redaction + Nosana summary (Qwen fallback)
│   ├── llm.py              OpenAI-compatible JSON calls + all prompts
│   ├── sandbox.py          Daytona SDK wrapper (v2 API, falls back to v0)
│   ├── notifier.py         notify_team(): DashboardNotifier + AlookNotifier stub
│   ├── preflight.py        checks every sponsor connection before the demo
│   └── static/index.html   the dashboard (vanilla JS, no build step)
├── logs/  backups/  reports/
```

## Setup (once)

```bash
cd night-shift
python3 -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                     # then fill it in
```

**Put the code on GitHub (public)** so Daytona can clone it. The simplest option is to push the whole project and leave `SHOP_REPO_SUBDIR` blank, so the `kopi_shop/` folder is found automatically:

```bash
git init && git add . && git commit -m "Night Shift"
gh repo create night-shift --public --source=. --push
# then in .env:  SHOP_REPO_URL=https://github.com/<you>/night-shift.git
```

`.env` is in `.gitignore`, so your keys stay local. If the clone fails or `SHOP_REPO_URL` is blank, Night Shift uploads the live code into the sandbox instead, so the demo still works. If the live code differs from GitHub (you forgot to push), the changed files are synced into the sandbox.

## Run

Use two terminals, both from the project root with the venv active:

```bash
# 1) the shop, with auto-reload ("redeploying" = writing a file)
cd kopi_shop && uvicorn app:app --port 8001 --reload

# 2) Night Shift (no --reload: it would kill a running pipeline)
uvicorn night_shift.main:app --port 8000
```

Open http://localhost:8001 (shop) and http://localhost:8000 (dashboard) side by side.

**Before you present**, run the preflight check. It tests Qwen, Nosana and the shop, and does a full Daytona dry run (create, clone, install, test, delete). That also warms Daytona up:

```bash
python -m night_shift.preflight
```

## The demo

1. "It's 3am, everyone's asleep." Press **💥 Break it** in the shop: 3 fake customers send an empty cart with `XMAS50` and checkout returns HTTP 500.
2. The dashboard turns 🔴. The timeline lights up: detected → logs scrubbed (the customer email disappears in the **before/after** tab) → sandbox up → bug reproduced 🔴 → fix written → tests 🟢 → replay ✅ 200 → reviewer verdict.
3. The **approval card** slides in. Tap **✅ Approve**.
4. Night Shift backs up the live file, writes the fix, waits for uvicorn to reload, replays the crashing request against the live shop, and shows **"✅ Resolved in Ns, nobody woke up."**
5. Press **Break it** again in the shop. It now works.
6. To rehearse again, press **🔄 Reset demo** in the shop (restores the buggy code). The dashboard keeps each run in its history.

## How each sponsor is used

| Sponsor | Where | What it does |
|---|---|---|
| **Daytona** | `sandbox.py`, steps 3–6 | Every experiment: clone, install, baseline tests, regression test, fix attempts, replay of the crash. The sandbox is deleted at the end. |
| **Qwen Cloud** | `llm.py`, steps 4, 5, 7, 10 | Writes the regression test, the fix (whole files, not diffs), the code review and the incident report. Only scrubbed data reaches it. |
| **Nosana** | `scrubber.py`, step 2 | An open-source model double-checks the regex-redacted logs and summarises them. If it's off or unreachable, Qwen does it on the already-redacted logs, labelled "fallback". |
| **Alook** | `notifier.py`, step 8 | The incident report and approval request go to the team room. **Stub for now** (see below); the dashboard card always works. |

## Safety rules (enforced in code, shown in the UI)

- **Human approval:** `IncidentManager.deploy_files()` refuses to write without an `approve` decision.
- **Sandbox only:** tests, patches and replays run in Daytona. The live folder is written only by deploy and rollback.
- **Scrubbed data only:** regex and key-based redaction run first. A guard then strips any known customer value from every prompt (`scrubber.make_guard`).
- **Anti-cheating:** the regression test is sha256-hashed once it fails correctly and re-verified before every test run. Patches that create, modify or delete tests, `conftest.py` or pytest config are rejected.
- **Retry limits:** 2 tries to reproduce and 3 fix attempts. After that the incident is marked **Needs a human 🧑‍💻**, with everything found so far.
- **Rollback:** every deploy backs up to `backups/<incident>/`. A failed health check rolls back automatically, and the ↩ button restores it any time.

## Milestone checks

1. **Shop + detection:** `cd kopi_shop && python -m pytest -q` (13 pass). Start both apps and press Break it. The dashboard opens an incident within 2 s, and repeat crashes increase the count instead of opening duplicates.
2. **Sandbox loop:** with `DAYTONA_API_KEY` and `QWEN_*` set, steps 3–6 go green and the Tests tab shows 🔴 then 🟢, with replays 💥 500 then ✅ 200.
3. **Approval + deploy:** Approve → live shop fixed → banner. ↩ Rollback brings the bug back.
4. **Nosana + report:** with `NOSANA_*` set, step 2 says Nosana instead of fallback, and the Report tab fills in.

## Alook: what's still needed

`AlookNotifier` in `night_shift/notifier.py` is a clearly marked stub. It already formats the report as chat markdown, with a link to the dashboard. Once the Alook team says how to post to a room from code, put the call in `_post()` and set `ALOOK_ENABLED=true`. If a room can call back, point it at `POST /api/incidents/{id}/approve` (body `{"by": "name"}`).

## API

`GET /status` · `POST /api/incidents/{id}/approve|reject|rollback|dismiss` · `GET /api/incidents/{id}/report.md`

## Troubleshooting

- **Daytona:** SDK 2.x has a `v2` and a `v0` API, and `DAYTONA_API=auto` tries v2 first. If sandboxes fail, try `DAYTONA_API=v0` and re-run the preflight check. If v2 has no default image, Night Shift registers `python:3.12` once (slow the first time).
- **Qwen returns bad JSON:** replies are fence-stripped and parsed leniently, then retried once. Some models reject `response_format`; that is detected and dropped automatically.
- **Nothing happens on Break it:** check the dashboard chip "watcher running" and that both apps use the same `logs/shop.log` (default).
- **Deploy health check fails:** the shop must run with `--reload` from inside `kopi_shop/`. Night Shift waits for the restart via `/health`'s `boot_id`.
