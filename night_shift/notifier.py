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
    incident_id = report.get("incident_id", "")
    lines += ["", "```diff", report.get("diff", "")[:3000], "```", "",
              f"Reply **approve {incident_id}** or **reject {incident_id}** here, "
              f"or use the dashboard: {report.get('dashboard_url', config.DASHBOARD_URL)}"]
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
    """Hands the incident to the team's Alook room.

    Alook brings the coding agents a team already runs (Claude Code, Codex, ...) into shared
    rooms with humans. Night Shift therefore talks to the room through an agent: every message
    is written to alook_outbox/, and the agent you added to the room relays it, then turns a
    human's "approve <id>" or "reject <id>" into a call to Night Shift's approval API.
    The agent's instructions are in docs/ALOOK_AGENT.md.

    If Alook exposes a direct posting API, put the call in _post() and set ALOOK_ENABLED=true;
    the outbox keeps working either way.
    """

    name = "alook"

    def notify_team(self, report: dict) -> dict:
        message = format_report_markdown(report)
        path = self._write_outbox(report, message)
        if config.ALOOK_ENABLED:
            try:
                self._post(message, report)
                return {"channel": self.name, "ok": True, "detail": f"posted to room {config.ALOOK_ROOM}"}
            except NotImplementedError:
                pass
            except Exception as exc:
                return {"channel": self.name, "ok": False, "queued": True,
                        "detail": f"direct post failed ({exc}); queued in {path}"}
        return {"channel": self.name, "ok": False, "queued": True,
                "detail": f"queued for the room agent: {path}", "preview": message}

    def _write_outbox(self, report: dict, message: str) -> str:
        outbox = config.ROOT / "alook_outbox"
        outbox.mkdir(parents=True, exist_ok=True)
        name = f"{report.get('incident_id', 'incident')}-{report.get('kind', 'note')}.md"
        (outbox / name).write_text(message + "\n", encoding="utf-8")
        return f"alook_outbox/{name}"

    def _post(self, message: str, report: dict) -> None:
        # Direct posting, once Alook documents an API for it.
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
