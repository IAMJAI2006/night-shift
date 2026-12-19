"""Night Shift dashboard server (port 8000).

Run from the project root:  uvicorn night_shift.main:app --port 8000
(no --reload: a reload would kill a running pipeline)
"""

from __future__ import annotations

import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse

from . import config
from .agent import IncidentManager
from .notifier import AlookNotifier, DashboardNotifier, MultiNotifier
from .state import OPEN_STATUSES, IncidentStore
from .watcher import LogWatcher

STATIC = Path(__file__).resolve().parent / "static"

store = IncidentStore()
notifier = MultiNotifier([DashboardNotifier(store), AlookNotifier()])
manager = IncidentManager(store, notifier)
watcher = LogWatcher(config.SHOP_LOG_PATH, manager.on_log_error, interval=config.POLL_SECONDS)

SAFETY_RULES = [
    {"id": "human-approval", "icon": "🔒", "text": "The live app only changes after a human approves"},
    {"id": "sandbox-only", "icon": "📦", "text": "Every experiment runs inside a Daytona sandbox"},
    {"id": "scrub", "icon": "🧽", "text": f"Only scrubbed data ever reaches {config.BRAIN_LABEL}"},
    {"id": "locked-test", "icon": "🧪", "text": "Regression test is hashed and locked once it fails"},
    {"id": "no-test-edits", "icon": "🚫", "text": "Patches that touch tests are rejected"},
    {"id": "retry-limit", "icon": "🔁", "text": f"Max {config.MAX_FIX_ATTEMPTS} fix attempts, then a human takes over"},
    {"id": "rollback", "icon": "↩️", "text": "Every deploy is backed up; rollback is one click"},
]


def keep_nosana_warm(stop: threading.Event) -> None:
    """Ping the Nosana model every 4 minutes so it is loaded on the GPU when an incident hits."""
    from . import llm
    while not stop.is_set():
        try:
            llm.nosana().ask("Reply with one JSON object only.", 'Return {"ok": true}', max_tokens=400)
        except Exception as exc:
            print(f"[night-shift] Nosana keep-warm ping failed: {exc}", flush=True)
        stop.wait(240)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    config.SHOP_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    watcher.start()
    stop_warm = threading.Event()
    if config.nosana_configured():
        threading.Thread(target=keep_nosana_warm, args=(stop_warm,), daemon=True, name="nosana-warm").start()
    print(f"[night-shift] watching {config.SHOP_LOG_PATH} every {config.POLL_SECONDS:.0f}s", flush=True)
    yield
    stop_warm.set()
    watcher.stop()


app = FastAPI(title="Night Shift", lifespan=lifespan)


def sponsors() -> dict:
    return {
        "daytona": {"ok": config.daytona_configured(),
                    "detail": f"SDK api={config.DAYTONA_API}" if config.daytona_configured() else "DAYTONA_API_KEY missing"},
        "brain": {"ok": config.brain_configured(),
                  "name": "Claude API" if config.LLM_PROVIDER == "claude" else "Qwen Cloud",
                  "detail": config.brain_model() or ("ANTHROPIC_API_KEY missing" if config.LLM_PROVIDER == "claude" else "QWEN_* missing")},
        "nosana": {"ok": config.nosana_configured(),
                   "detail": config.NOSANA_MODEL if config.nosana_configured()
                   else (f"off (USE_NOSANA=false): {config.BRAIN_LABEL} fallback" if not config.USE_NOSANA
                         else f"endpoint missing: {config.BRAIN_LABEL} fallback")},
        "alook": {"ok": config.ALOOK_ENABLED,
                  "detail": "room " + config.ALOOK_ROOM if config.ALOOK_ENABLED else "outbox for the room agent"},
    }


@app.get("/")
def dashboard():
    return FileResponse(STATIC / "index.html")


@app.get("/status")
def status(incident: Optional[str] = None):
    selected = store.get(incident) if incident else store.current()
    incidents = store.all()
    open_now = [i for i in incidents if i.status in OPEN_STATUSES]
    return {
        "now": time.time(),
        "status": "incident" if open_now else "ok",
        "current": selected.to_dict() if selected else None,
        "history": [i.brief() for i in reversed(incidents)],
        "watcher": watcher.info(),
        "sponsors": sponsors(),
        "safety_rules": SAFETY_RULES,
        "shop_url": config.SHOP_URL,
        "brain": config.BRAIN_LABEL,
    }


def _incident_or_404(incident_id: str):
    incident = store.get(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail="incident not found")
    return incident


@app.post("/api/incidents/{incident_id}/approve")
def approve(incident_id: str, payload: dict = Body(default={})):
    ok, message = manager.decide(incident_id, "approve", str(payload.get("by") or "on-call human"))
    if not ok:
        raise HTTPException(status_code=409, detail=message)
    return {"ok": True}


@app.post("/api/incidents/{incident_id}/reject")
def reject(incident_id: str, payload: dict = Body(default={})):
    ok, message = manager.decide(incident_id, "reject", str(payload.get("by") or "on-call human"))
    if not ok:
        raise HTTPException(status_code=409, detail=message)
    return {"ok": True}


@app.post("/api/incidents/{incident_id}/rollback")
def rollback(incident_id: str):
    incident = _incident_or_404(incident_id)
    ok, message = manager.rollback(incident)
    if not ok:
        raise HTTPException(status_code=409, detail=message)
    return {"ok": True}


@app.post("/api/incidents/{incident_id}/dismiss")
def dismiss(incident_id: str):
    ok, message = manager.dismiss(incident_id)
    if not ok:
        raise HTTPException(status_code=409, detail=message)
    return {"ok": True}


@app.get("/api/incidents/{incident_id}/report.md", response_class=PlainTextResponse)
def report(incident_id: str):
    incident = _incident_or_404(incident_id)
    if not incident.report_md:
        raise HTTPException(status_code=404, detail="no report yet")
    return incident.report_md
