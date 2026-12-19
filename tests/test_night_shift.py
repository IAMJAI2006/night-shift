"""Offline unit tests for Night Shift's safety-critical parts. Run: python -m pytest tests -q"""

import json
import sys
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from night_shift import agent, llm, scrubber  # noqa: E402
from night_shift.watcher import error_signature  # noqa: E402

CRASH = {
    "ts": "2026-12-19T07:43:09.120+00:00",
    "level": "ERROR",
    "event": "unhandled_exception",
    "method": "POST",
    "path": "/checkout",
    "error_type": "ZeroDivisionError",
    "message": "division by zero",
    "traceback": (
        'Traceback (most recent call last):\n'
        '  File "/Users/jai/night-shift/kopi_shop/app.py", line 84, in checkout\n'
        '    receipt = price_cart(body["items"], order.promo_code)\n'
        '  File "/Users/jai/night-shift/kopi_shop/pricing.py", line 48, in _apply_festive\n'
        '    share = discount / len(lines)\n'
        'ZeroDivisionError: division by zero\n'
    ),
    "request_body": {
        "items": [],
        "promo_code": "XMAS50",
        "customer": {"name": "Tan Wei Ming", "email": "weiming.tan41@example.com", "phone": "+65 9123 4567"},
    },
}


# ---- scrubbing -------------------------------------------------------------------------

def test_regex_removes_emails_phones_and_cards():
    counts = Counter()
    text = "mail a.b+c@example.com, call +65 9123 4567 or 81234567, card 4242 4242 4242 4242"
    out = scrubber.redact_text(text, counts)
    for secret in ("a.b+c@example.com", "9123 4567", "81234567", "4242 4242 4242 4242"):
        assert secret not in out
    assert counts["email"] == 1 and counts["card"] == 1 and counts["phone"] == 2


def test_regex_leaves_timestamps_prices_and_line_numbers_alone():
    text = 'ts 2026-12-19T07:43:09.120+00:00 total_cents 580 line 48 request a3f9c2e1b7d4'
    assert scrubber.redact_text(text, Counter()) == text


def test_every_field_of_the_customer_object_is_redacted():
    out = scrubber.redact_value(CRASH, Counter())
    assert out["request_body"]["customer"] == {
        "name": "[REDACTED_NAME]", "email": "[REDACTED_EMAIL]", "phone": "[REDACTED_PHONE]",
    }
    assert out["request_body"]["items"] == [] and out["request_body"]["promo_code"] == "XMAS50"


def test_home_folder_names_are_anonymised_in_tracebacks():
    out = scrubber.redact_value(CRASH, Counter())
    assert "/Users/jai/" not in out["traceback"] and "/Users/[USER]/" in out["traceback"]


def test_guard_strips_any_known_personal_value_that_slipped_through():
    values = scrubber.collect_personal_values([CRASH])
    assert {"Tan Wei Ming", "weiming.tan41@example.com", "+65 9123 4567"} <= values
    leaks = []
    guard = scrubber.make_guard(values, leaks.append)
    cleaned = guard("Customer Tan Wei Ming (weiming.tan41@example.com) hit the bug")
    assert "Tan Wei Ming" not in cleaned and "example.com" not in cleaned
    assert leaks == [2]


def test_scrub_without_any_model_still_produces_a_clean_summary(monkeypatch):
    monkeypatch.setattr(scrubber.config, "nosana_configured", lambda: False)
    monkeypatch.setattr(scrubber.config, "brain_configured", lambda: False)
    values = scrubber.collect_personal_values([CRASH])
    result = scrubber.scrub_incident([CRASH], "ZeroDivisionError", "pricing.py:48", 3,
                                     scrubber.make_guard(values, lambda n: None))
    assert result["provider"] == "Regex only" and result["fallback"]
    dumped = json.dumps(result)
    assert not any(value in dumped for value in values)
    assert result["summary"]["count"] == 3
    assert result["summary"]["sample_request"]["promo_code"] == "XMAS50"


# ---- detection -------------------------------------------------------------------------

def test_signature_points_at_the_deepest_frame_in_app_code():
    signature, location, func = error_signature(CRASH, Path("/Users/jai/night-shift/kopi_shop"))
    assert location == "pricing.py:48" and func == "_apply_festive"
    assert signature == "ZeroDivisionError@pricing.py:48"


# ---- patch safety ----------------------------------------------------------------------

@pytest.mark.parametrize("path", [
    "tests/test_shop.py", "tests/test_regression.py", "conftest.py", "tests/conftest.py",
    "pytest.ini", "pyproject.toml", "setup.cfg", "test_anything.py",
])
def test_patches_may_not_touch_tests_or_test_config(path):
    problem = agent.patch_path_problem(path)
    assert problem is not None and problem[0] == "no-test-edits"


@pytest.mark.parametrize("path", ["../app.py", "/etc/passwd", "original/pricing.py", "static/index.html", ""])
def test_patches_may_not_escape_or_touch_non_source_files(path):
    assert agent.patch_path_problem(path) is not None


def test_patches_to_source_files_are_allowed():
    assert agent.patch_path_problem("pricing.py") is None
    assert agent.patch_path_problem("app.py") is None


def _pipeline_with(live):
    pipeline = agent.Pipeline.__new__(agent.Pipeline)
    pipeline.live = live
    return pipeline


def test_validate_patch_maps_repo_prefixes_and_rejects_bad_files():
    pipeline = _pipeline_with({"pricing.py": b"x = 1\n", "tests/test_shop.py": b"def test(): pass\n"})
    patch, problems = pipeline.validate_patch([
        {"path": "kopi_shop/pricing.py", "new_content": "x = 2\n"},
        {"path": "tests/test_shop.py", "new_content": "def test(): pass\n"},
        {"path": "broken.py", "new_content": "def (:\n"},
    ])
    assert patch == {"pricing.py": "x = 2\n"}
    rules = sorted(rule for rule, _ in problems)
    assert rules == ["format", "no-test-edits"]


def test_unchanged_files_are_not_part_of_the_patch():
    pipeline = _pipeline_with({"pricing.py": b"x = 1\n"})
    patch, problems = pipeline.validate_patch([{"path": "pricing.py", "new_content": "x = 1\n"}])
    assert patch == {} and problems == []


def test_diff_is_a_real_unified_diff():
    diff = agent.make_diff({"pricing.py": "a\nb\nc\n"}, {"pricing.py": "a\nc\n"})
    assert "--- a/pricing.py" in diff and "+++ b/pricing.py" in diff and "\n+b\n" in diff


# ---- model output handling --------------------------------------------------------------

@pytest.mark.parametrize("reply", [
    '{"ok": true}',
    '```json\n{"ok": true}\n```',
    '<think>let me see</think>\n{"ok": true}',
    'Sure! Here it is: {"ok": true} Hope that helps.',
])
def test_json_replies_are_parsed_whatever_the_wrapping(reply):
    assert llm.parse_json_reply(reply) == {"ok": True}


def test_raw_newlines_inside_code_strings_are_tolerated():
    reply = '{"test_code": "def test():\n    assert 1\n"}'
    assert llm.parse_json_reply(reply)["test_code"].startswith("def test():")


def test_non_json_replies_raise():
    with pytest.raises(ValueError):
        llm.parse_json_reply("I could not do that.")
