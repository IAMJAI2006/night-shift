"""In-memory incident store. Everything the dashboard shows comes from here."""

from __future__ import annotations

import copy
import threading
import time
import uuid
from datetime import datetime
from typing import Dict, List, Optional

from . import config

STEP_DEFS = [
    {"key": "detect", "label": "Detect", "sponsor": "Watcher"},
    {"key": "scrub", "label": "Scrub private data", "sponsor": "Nosana"},
    {"key": "sandbox", "label": "Spin up sandbox", "sponsor": "Daytona"},
    {"key": "reproduce", "label": "Reproduce the bug", "sponsor": "Qwen + Daytona"},
    {"key": "fix", "label": "Write a fix", "sponsor": "Qwen + Daytona"},
    {"key": "prove", "label": "Replay the crash", "sponsor": "Daytona"},
    {"key": "review", "label": "Code review", "sponsor": "Qwen"},
    {"key": "ask", "label": "Ask a human", "sponsor": "Alook"},
    {"key": "deploy", "label": "Deploy + health check", "sponsor": "Night Shift"},
    {"key": "report", "label": "Incident report", "sponsor": "Qwen"},
]

# An incident in one of these states still "owns" its error signature, so new
# occurrences of the same error are counted on it instead of opening a duplicate.
OPEN_STATUSES = {"investigating", "awaiting_approval", "deploying", "needs_human"}

LOCK = threading.RLock()


def parse_ts(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class Incident:
    def __init__(self, signature: str, error_type: str, location: str, func: str, entry: dict, raw_line: str):
        now = time.time()
        self.id = time.strftime("%H%M%S") + "-" + uuid.uuid4().hex[:4]
        self.signature = signature
        self.error_type = error_type
        self.location = location
        self.func = func
        self.method = entry.get("method", "POST")
        self.path = entry.get("path", "/")
        self.title = f"{error_type} in {location} ({self.method} {self.path})"
        crash_ts = parse_ts(entry.get("ts"))
        self.started_at = min(crash_ts, now) if crash_ts else now
        self.detected_at = now
        self.status = "investigating"
        self.status_detail = ""
        self.steps: Dict[str, dict] = {
            d["key"]: {"state": "pending", "detail": "", "started_at": None, "finished_at": None} for d in STEP_DEFS
        }
        # Raw entries hold customer data. They stay on this machine (shown only in the
        # local dashboard's BEFORE panel) and are never sent to Qwen.
        self.entries: List[dict] = [entry]
        self.raw_lines: List[str] = [raw_line]
        self.count = 1
        self.events: List[dict] = []
        self.scrub: dict = {}
        self.summary: dict = {}
        self.sample_request: dict = {}
        self.tests: List[dict] = []
        self.replays: List[dict] = []
        self.regression: dict = {}
        self.root_cause = ""
        self.suspected_file = ""
        self.explanation = ""
        self.patch: Dict[str, str] = {}
        self.originals: Dict[str, Optional[str]] = {}
        self.diff = ""
        self.fix_attempts = 0
        self.guards: List[dict] = []
        self.review: Optional[dict] = None
        self.approval_request: Optional[dict] = None
        self.notifications: List[dict] = []
        self.decision: Optional[dict] = None
        self.decision_event = threading.Event()
        self.deploy: dict = {}
        self.report_md = ""
        self.report_path = ""
        self.sandbox: dict = {}
        self.resolved_at: Optional[float] = None

    # ---- mutation helpers (all take the global lock) -------------------------
    def step(self, key: str, state: str, detail: Optional[str] = None) -> None:
        with LOCK:
            step = self.steps[key]
            now = time.time()
            if state in ("running", "waiting") and step["started_at"] is None:
                step["started_at"] = now
            if state in ("done", "failed", "skipped"):
                step["started_at"] = step["started_at"] or now
                step["finished_at"] = now
            elif state == "running":
                step["finished_at"] = None
            step["state"] = state
            if detail is not None:
                step["detail"] = detail
        if detail:
            self.log(f"[{key}] {detail}")

    def log(self, message: str) -> None:
        with LOCK:
            self.events.append({"at": time.time(), "message": message})
        print(f"[night-shift {self.id}] {message}", flush=True)

    def set(self, **fields) -> None:
        with LOCK:
            for name, value in fields.items():
                setattr(self, name, value)

    def add_test(self, title: str, command: str, exit_code: int, output: str, expect: str = "pass") -> dict:
        ok = (exit_code == 0) if expect == "pass" else (exit_code != 0)
        run = {
            "title": title, "command": command, "exit_code": exit_code, "output": output,
            "expect": expect, "ok": ok, "passed": exit_code == 0, "at": time.time(),
        }
        with LOCK:
            self.tests.append(run)
        return run

    def add_replay(self, label: str, status: Optional[int], body: str, target: str) -> dict:
        replay = {
            "label": label, "status": status, "body": body, "target": target,
            "ok": status is not None and status < 500, "at": time.time(),
        }
        with LOCK:
            self.replays.append(replay)
        return replay

    def add_guard(self, rule: str, message: str, blocked: bool = True) -> None:
        with LOCK:
            self.guards.append({"rule": rule, "message": message, "blocked": blocked, "at": time.time()})
        self.log(f"[guard:{rule}] {message}")

    # ---- reading -----------------------------------------------------------
    def elapsed(self) -> float:
        end = self.resolved_at or time.time()
        return round(end - self.started_at, 1)

    def brief(self) -> dict:
        with LOCK:
            return {
                "id": self.id, "title": self.title, "status": self.status, "count": self.count,
                "started_at": self.started_at, "resolved_at": self.resolved_at, "elapsed": self.elapsed(),
            }

    def to_dict(self) -> dict:
        with LOCK:
            steps = []
            for d in STEP_DEFS:
                s = dict(self.steps[d["key"]])
                s.update(d)
                s["sponsor"] = s["sponsor"].replace("Qwen", config.BRAIN_LABEL)
                if s["finished_at"]:
                    s["at_elapsed"] = round(s["finished_at"] - self.started_at, 1)
                elif s["started_at"]:
                    s["at_elapsed"] = round(s["started_at"] - self.started_at, 1)
                else:
                    s["at_elapsed"] = None
                steps.append(s)
            data = {
                "id": self.id, "signature": self.signature, "title": self.title, "error_type": self.error_type,
                "location": self.location, "method": self.method, "path": self.path,
                "status": self.status, "status_detail": self.status_detail, "count": self.count,
                "started_at": self.started_at, "detected_at": self.detected_at, "resolved_at": self.resolved_at,
                "elapsed": self.elapsed(), "steps": steps, "events": self.events[-60:],
                "raw_before": self.raw_lines[0] if self.raw_lines else "",
                "scrub": self.scrub, "summary": self.summary, "sample_request": self.sample_request,
                "tests": self.tests, "replays": self.replays, "regression": self.regression,
                "root_cause": self.root_cause, "suspected_file": self.suspected_file,
                "explanation": self.explanation, "diff": self.diff, "changed_files": sorted(self.patch),
                "fix_attempts": self.fix_attempts, "guards": self.guards, "review": self.review,
                "approval_request": self.approval_request, "notifications": self.notifications,
                "decision": self.decision, "deploy": self.deploy, "report_md": self.report_md,
                "report_path": self.report_path, "sandbox": self.sandbox,
            }
            return copy.deepcopy(data)


class IncidentStore:
    def __init__(self) -> None:
        self._incidents: Dict[str, Incident] = {}

    def add(self, incident: Incident) -> None:
        with LOCK:
            self._incidents[incident.id] = incident

    def get(self, incident_id: str) -> Optional[Incident]:
        with LOCK:
            return self._incidents.get(incident_id)

    def find_open(self, signature: str) -> Optional[Incident]:
        with LOCK:
            for incident in reversed(list(self._incidents.values())):
                if incident.signature == signature and incident.status in OPEN_STATUSES:
                    return incident
        return None

    def all(self) -> List[Incident]:
        with LOCK:
            return list(self._incidents.values())

    def current(self) -> Optional[Incident]:
        """The newest open incident, else the newest incident of any kind."""
        with LOCK:
            items = list(self._incidents.values())
        for incident in reversed(items):
            if incident.status in OPEN_STATUSES:
                return incident
        return items[-1] if items else None
