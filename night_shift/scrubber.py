"""Step 2: remove customer data from logs before any of it leaves this machine.

Layer 1 (always): regex + key-based redaction, done locally.
Layer 2: an open-source model on Nosana double-checks and summarises the redacted logs.
         Fallback: the brain model (Qwen or Claude) on the already-redacted logs. Last resort: a regex-only summary.
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from typing import Callable, Iterable, List, Set, Tuple

from . import config, llm

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
CARD_RE = re.compile(r"(?<![\d.])(?:\d[ -]?){12,18}\d(?![\d.])")
SG_PHONE_RE = re.compile(r"(?<![\w+])(?:\+?65[\s-]?)?[689]\d{3}[\s-]?\d{4}(?!\d)")
INTL_PHONE_RE = re.compile(r"(?<![\w+])\+\d{1,3}[\s-]?\d{2,4}[\s-]?\d{3,4}(?:[\s-]?\d{1,4})?(?!\d)")
HOME_RE = re.compile(r"(/Users/|/home/|[A-Za-z]:\\Users\\)([^/\\\s\"']+)")

# Every string inside one of these objects is personal data, whatever it looks like.
PERSONAL_OBJECTS = {"customer", "user", "contact", "billing", "shipping", "account_holder"}

TOKENS = {"email": "[REDACTED_EMAIL]", "phone": "[REDACTED_PHONE]", "card": "[REDACTED_CARD]"}


def redact_text(text: str, counts: Counter) -> str:
    def sub(pattern: re.Pattern, kind: str, value: str, replacement: str) -> str:
        def _replace(match: re.Match) -> str:
            counts[kind] += 1
            return replacement if replacement != "home" else match.group(1) + "[USER]"
        return pattern.sub(_replace, value)

    text = sub(EMAIL_RE, "email", text, TOKENS["email"])
    text = sub(CARD_RE, "card", text, TOKENS["card"])
    text = sub(SG_PHONE_RE, "phone", text, TOKENS["phone"])
    text = sub(INTL_PHONE_RE, "phone", text, TOKENS["phone"])
    text = sub(HOME_RE, "home_path", text, "home")
    return text


def redact_value(value, counts: Counter, personal: bool = False):
    """Recursively redact a parsed JSON value."""
    if isinstance(value, dict):
        out = {}
        for key, inner in value.items():
            if personal and isinstance(inner, str):
                if inner:
                    kind = key.lower()
                    counts[kind if kind in ("email", "phone", "name") else "personal"] += 1
                    out[key] = f"[REDACTED_{key.upper()}]"
                else:
                    out[key] = inner
            else:
                out[key] = redact_value(inner, counts, personal or key.lower() in PERSONAL_OBJECTS)
        return out
    if isinstance(value, list):
        return [redact_value(item, counts, personal) for item in value]
    if isinstance(value, str):
        return f"[REDACTED]" if personal and value else redact_text(value, counts)
    return value


def collect_personal_values(entries: Iterable[dict]) -> Set[str]:
    """Every concrete piece of personal data in the raw entries (used to prove nothing leaks)."""
    found: Set[str] = set()

    def walk(value, personal: bool = False):
        if isinstance(value, dict):
            for key, inner in value.items():
                walk(inner, personal or key.lower() in PERSONAL_OBJECTS)
        elif isinstance(value, list):
            for item in value:
                walk(item, personal)
        elif isinstance(value, str):
            if personal and len(value.strip()) >= 3:
                found.add(value.strip())
            for pattern in (EMAIL_RE, CARD_RE, SG_PHONE_RE, INTL_PHONE_RE):
                found.update(m.group(0).strip() for m in pattern.finditer(value))

    for entry in entries:
        walk(entry)
    return {value for value in found if len(value) >= 3}


def make_guard(personal_values: Set[str], on_leak: Callable[[int], None]) -> Callable[[str], str]:
    """A last check before text goes to an outside model: removes any known personal value."""
    ordered = sorted(personal_values, key=len, reverse=True)

    def guard(text: str) -> str:
        leaks = 0
        for value in ordered:
            if value in text:
                leaks += text.count(value)
                text = text.replace(value, "[REDACTED]")
        if leaks:
            on_leak(leaks)
        return text

    return guard


def _trim_traceback(entry: dict, keep: int = 25) -> dict:
    trimmed = dict(entry)
    tb = trimmed.get("traceback")
    if isinstance(tb, str):
        lines = tb.splitlines()
        if len(lines) > keep:
            trimmed["traceback"] = "\n".join(["..."] + lines[-keep:])
    return trimmed


def _frames(entry: dict) -> List[Tuple[str, str]]:
    return [(f.split("/")[-1].split("\\")[-1], line) for f, line, _ in
            re.findall(r'File "([^"]+)", line (\d+), in (\S+)', entry.get("traceback") or "")]


def scrub_incident(entries: List[dict], error_type: str, location: str, count: int,
                   guard: Callable[[str], str]) -> dict:
    started = time.time()
    counts: Counter = Counter()
    scrubbed = [redact_value(entry, counts) for entry in entries]
    first = scrubbed[0]
    sample_request = first.get("request_body") if isinstance(first.get("request_body"), dict) else {}
    log_lines = [json.dumps(_trim_traceback(entry), ensure_ascii=False) for entry in scrubbed[:3]]

    attempts = []
    reasons = []
    if config.nosana_configured():
        attempts.append(("Nosana", config.NOSANA_MODEL, llm.nosana))
    else:
        reasons.append("USE_NOSANA=false" if not config.USE_NOSANA else "Nosana endpoint not set in .env")
    if config.brain_configured():
        attempts.append((config.BRAIN_LABEL, config.brain_model(), llm.brain))

    provider, model, summary = "Regex only", "", None
    for name, model_name, factory in attempts:
        try:
            summary = factory().ask(
                llm.SUMMARIZE_SYSTEM,
                llm.summarize_prompt(log_lines, count, error_type, location),
                max_tokens=2500,  # reasoning models think before they answer
                guard=guard,
            )
            provider, model = name, model_name
            break
        except Exception as exc:
            reasons.append(f"{name} unavailable: {str(exc)[:160]}")

    fallback = provider != "Nosana"
    if not isinstance(summary, dict):
        summary = {}

    message = redact_text(str(entries[0].get("message", "")), Counter())
    method, path = entries[0].get("method", "POST"), entries[0].get("path", "/")
    result = {
        "summary": str(summary.get("summary") or f"{method} {path} crashed with {error_type} ({message}) "
                                                   f"at {location}. {count} request(s) got HTTP 500."),
        "error_type": str(summary.get("error_type") or error_type),
        "location": location,
        "count": count,
        # The replay must be byte-exact, so it always uses the regex-scrubbed request body.
        "sample_request": sample_request,
    }
    model_location = str(summary.get("location") or "")
    if any(model_location.endswith(f"{name}:{line}") for name, line in _frames(entries[0])):
        result["location"] = model_location

    # Belt and braces: run the regex again over the model's output, then the exact-value guard.
    final_counts: Counter = Counter()
    result = redact_value(result, final_counts)
    result = json.loads(guard(json.dumps(result, ensure_ascii=False)))

    return {
        "provider": provider,
        "model": model,
        "fallback": fallback,
        "fallback_reason": "; ".join(reasons) if fallback else "",
        "counts": dict(counts),
        "after_line": json.dumps(first, ensure_ascii=False),
        "summary": result,
        "duration": round(time.time() - started, 1),
    }
