"""Step 8: tell the team and ask for approval.

notify_team(report) goes to every notifier. The dashboard notifier always works;
the Alook notifier is a stub until we know how to post to a room from code.
"""

from __future__ import annotations

from typing import List

from . import config


def format_report_markdown(report: dict) -> str:
    """The approval request as chat-friendly markdown (used for Alook)."""
    if report.get("kind") == "needs_human":
        return (
            f"🧑‍💻 **Night Shift needs a human:** {report.get('title', '')}\n"
            f"I stopped because: {report.get('reason', '')}\n"
            f"Everything I found so far: {report.get('dashboard_url', config.DASHBOARD_URL)}"
        )
    if report.get("kind") == "resolved":
        return (
            f"✅ **Resolved in {report.get('elapsed', '?')}s**: {report.get('title', '')}\n"
            f"Approved by {report.get('approved_by', 'a human')}. Full report: {report.get('report_url', '')}"
        )
    tests = report.get("tests", {})
    lines = [
        f"🌙 **Night Shift needs a human:** {report.get('title', '')}",
        "",
        f"**What happened:** {report.get('summary', '')}",
        f"**Root cause:** {report.get('root_cause', '')}",
        f"**Fix:** {report.get('explanation', '')}",
        f"**Tests:** {tests.get('passed', '?')} passed, regression test 🔴 → 🟢",
        f"**Replay of the crashing request:** HTTP {report.get('replay_status', '?')}",
        f"**Reviewer:** {report.get('review_verdict', '?')}",
    ]
    for comment in report.get("review_comments", [])[:4]:
        lines.append(f"  • {comment}")
    lines += ["", "```diff", report.get("diff", "")[:3000], "```", "",
              f"Approve or reject: {report.get('dashboard_url', config.DASHBOARD_URL)}"]
    return "\n".join(lines)


class Notifier:
    name = "notifier"

    def notify_team(self, report: dict) -> dict:  # pragma: no cover - interface
        raise NotImplementedError


class DashboardNotifier(Notifier):
    """Shows the approval card in the Night Shift dashboard. Always available."""

    name = "dashboard"

    def __init__(self, store):
        self.store = store

    def notify_team(self, report: dict) -> dict:
        incident = self.store.get(report["incident_id"])
        if incident is None:
            return {"channel": self.name, "ok": False, "detail": "incident not found"}
        if report.get("kind") == "approval":
            incident.set(approval_request=report)
            return {"channel": self.name, "ok": True, "detail": "approval card shown"}
        return {"channel": self.name, "ok": True, "detail": "shown in dashboard"}


class AlookNotifier(Notifier):
    """Posts the incident report to an Alook room.

    =====================================================================
    TODO(ALOOK): STUB. Wire this up once the Alook team says how to post
    to a room from code. What's needed:
      1. How to authenticate (API key? token? where to get it?)
      2. The endpoint or SDK call that posts a message into a room
      3. Whether a room message can carry buttons, or only text/links
         (if only text, the dashboard link in the message is enough)
      4. Optional: can an Alook room call back into Night Shift?
         If so, point it at POST /api/incidents/{id}/approve
    Put the call in _post() below. Config lives in .env:
      ALOOK_ENABLED=true, ALOOK_ROOM=..., ALOOK_API_KEY=...
    =====================================================================
    """

    name = "alook"

    def notify_team(self, report: dict) -> dict:
        message = format_report_markdown(report)
        if not config.ALOOK_ENABLED:
            return {"channel": self.name, "ok": False, "stub": True,
                    "detail": "stub: not wired up yet (set ALOOK_ENABLED once _post() is written)",
                    "preview": message}
        try:
            self._post(message, report)
            return {"channel": self.name, "ok": True, "detail": f"posted to room {config.ALOOK_ROOM}"}
        except NotImplementedError:
            return {"channel": self.name, "ok": False, "stub": True,
                    "detail": "stub: AlookNotifier._post() is not written yet", "preview": message}
        except Exception as exc:
            return {"channel": self.name, "ok": False, "detail": f"Alook post failed: {exc}"}

    def _post(self, message: str, report: dict) -> None:
        # TODO(ALOOK): replace with the real call, for example:
        #   httpx.post(<alook endpoint>, headers={...}, json={"room": config.ALOOK_ROOM, "text": message})
        raise NotImplementedError


class MultiNotifier(Notifier):
    """Sends to every channel; one failing channel never blocks the others."""

    name = "all"

    def __init__(self, notifiers: List[Notifier]):
        self.notifiers = notifiers

    def notify_team(self, report: dict) -> List[dict]:
        results = []
        for notifier in self.notifiers:
            try:
                results.append(notifier.notify_team(report))
            except Exception as exc:
                results.append({"channel": notifier.name, "ok": False, "detail": str(exc)})
        return results
