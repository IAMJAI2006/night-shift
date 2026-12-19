"""JSON calls to the "brain" model (Qwen Cloud or Claude) and the Nosana-hosted model, plus the prompts."""

from __future__ import annotations

import json
import re
from typing import Callable, Dict, List, Optional

from openai import BadRequestError, OpenAI

from . import config


class LLMError(Exception):
    pass


FENCE_RE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*\n?|\n?\s*```\s*$")
THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)


def parse_json_reply(text: str) -> dict:
    """Parse a model reply into a dict: strips <think> blocks and ``` fences, tolerates
    raw newlines inside strings, and falls back to the outermost {...}."""
    if not text:
        raise ValueError("empty reply")
    cleaned = THINK_RE.sub("", text).strip()
    cleaned = FENCE_RE.sub("", cleaned).strip()
    candidates = [cleaned]
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end > start:
        candidates.append(cleaned[start: end + 1])
    for candidate in candidates:
        for strict in (True, False):
            try:
                value = json.loads(candidate, strict=strict)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                return value
    raise ValueError("reply is not a JSON object")


class JsonLLM:
    """A chat model that must answer with one JSON object."""

    def __init__(self, label: str, base_url: str, api_key: str, model: str, timeout: float = 120,
                 qwen_options: bool = False):
        self.label = label
        self.model = model
        self.client = OpenAI(base_url=base_url, api_key=api_key or "not-needed", timeout=timeout, max_retries=1)
        self.json_mode = True
        self.send_max_tokens = True
        self.extra_body: Optional[dict] = None
        self.qwen_options = qwen_options

    def _create(self, messages: List[dict], max_tokens: int, temperature: float):
        kwargs = {"model": self.model, "messages": messages, "temperature": temperature}
        if self.send_max_tokens:
            kwargs["max_tokens"] = max_tokens
        if self.json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        if self.extra_body:
            kwargs["extra_body"] = self.extra_body
        return self.client.chat.completions.create(**kwargs)

    def _complete(self, messages: List[dict], max_tokens: int, temperature: float) -> str:
        for _ in range(4):
            try:
                response = self._create(messages, max_tokens, temperature)
                return response.choices[0].message.content or ""
            except BadRequestError as exc:
                message = str(exc).lower()
                # Adapt once to what this endpoint accepts, then retry.
                if self.qwen_options and "enable_thinking" in message and not self.extra_body:
                    self.extra_body = {"enable_thinking": False}
                    continue
                if self.send_max_tokens and "max_tokens" in message:
                    self.send_max_tokens = False
                    continue
                if self.json_mode and ("response_format" in message or "json" in message):
                    self.json_mode = False
                    continue
                raise LLMError(f"{self.label} rejected the request: {exc}") from exc
            except Exception as exc:
                raise LLMError(f"{self.label} call failed: {exc}") from exc
        raise LLMError(f"{self.label} kept rejecting the request")

    def ask(self, system: str, user: str, *, max_tokens: int = 4000, temperature: float = 0.2,
            guard: Optional[Callable[[str], str]] = None) -> dict:
        if guard:
            system, user = guard(system), guard(user)
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        text = self._complete(messages, max_tokens, temperature)
        try:
            return parse_json_reply(text)
        except ValueError:
            # Retry once, telling the model what went wrong.
            messages += [
                {"role": "assistant", "content": text[:4000]},
                {"role": "user", "content": "That was not a valid JSON object. Reply again with ONLY the JSON object, no prose, no code fences."},
            ]
            text = self._complete(messages, max_tokens, temperature)
            try:
                return parse_json_reply(text)
            except ValueError as exc:
                raise LLMError(f"{self.label} did not return valid JSON: {text[:300]!r}") from exc


def qwen() -> JsonLLM:
    if not config.qwen_configured():
        raise LLMError("Qwen is not configured: set QWEN_BASE_URL, QWEN_API_KEY and QWEN_MODEL in .env")
    return JsonLLM("Qwen", config.QWEN_BASE_URL, config.QWEN_API_KEY, config.QWEN_MODEL, timeout=150,
                   qwen_options=True)


class ClaudeJSON:
    """Claude via the Anthropic API, with the same ask() as JsonLLM."""

    def __init__(self, model: str, api_key: str, timeout: float = 150):
        import anthropic
        self.label = "Claude"
        self.model = model
        self.anthropic = anthropic
        self.client = anthropic.Anthropic(api_key=api_key, timeout=timeout, max_retries=1)
        self.send_temperature = True

    def _complete(self, system: str, messages: List[dict], max_tokens: int, temperature: float) -> str:
        for _ in range(2):
            kwargs = {"model": self.model, "system": system, "messages": messages, "max_tokens": max_tokens}
            if self.send_temperature:
                kwargs["temperature"] = temperature
            try:
                response = self.client.messages.create(**kwargs)
                return "".join(getattr(block, "text", "") for block in response.content)
            except self.anthropic.BadRequestError as exc:
                if self.send_temperature and "temperature" in str(exc).lower():
                    self.send_temperature = False
                    continue
                raise LLMError(f"Claude rejected the request: {exc}") from exc
            except Exception as exc:
                raise LLMError(f"Claude call failed: {exc}") from exc
        raise LLMError("Claude kept rejecting the request")

    def ask(self, system: str, user: str, *, max_tokens: int = 4000, temperature: float = 0.2,
            guard: Optional[Callable[[str], str]] = None) -> dict:
        if guard:
            system, user = guard(system), guard(user)
        messages = [{"role": "user", "content": user}]
        text = self._complete(system, messages, max_tokens, temperature)
        try:
            return parse_json_reply(text)
        except ValueError:
            messages += [
                {"role": "assistant", "content": text[:4000] or "(empty)"},
                {"role": "user", "content": "That was not a valid JSON object. Reply again with ONLY the JSON object, no prose, no code fences."},
            ]
            text = self._complete(system, messages, max_tokens, temperature)
            try:
                return parse_json_reply(text)
            except ValueError as exc:
                raise LLMError(f"Claude did not return valid JSON: {text[:300]!r}") from exc


def claude() -> ClaudeJSON:
    if not config.claude_configured():
        raise LLMError("Claude is not configured: set ANTHROPIC_API_KEY (and optionally CLAUDE_MODEL) in .env")
    return ClaudeJSON(config.CLAUDE_MODEL, config.ANTHROPIC_API_KEY)


def brain():
    """The model that writes tests, fixes, reviews and reports (LLM_PROVIDER in .env)."""
    return claude() if config.LLM_PROVIDER == "claude" else qwen()


def nosana() -> JsonLLM:
    return JsonLLM("Nosana", config.NOSANA_BASE_URL, config.NOSANA_API_KEY, config.NOSANA_MODEL, timeout=30)


# --------------------------------------------------------------------------------------
# Prompts
# --------------------------------------------------------------------------------------

def _files_block(files: Dict[str, str]) -> str:
    parts = []
    for path, content in files.items():
        parts.append(f"### {path}\n```python\n{content}\n```")
    return "\n\n".join(parts)


def _j(value) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False)


SUMMARIZE_SYSTEM = (
    "You are a privacy filter and log analyst. You receive application error logs that have "
    "already passed a regex redaction. Remove any personal data that is still left (names, emails, "
    "phone numbers, addresses, card numbers, anything tied to a person) and summarise the incident "
    "for an engineer. Reply with one JSON object only."
)


def summarize_prompt(log_lines: List[str], count: int, error_type: str, location: str) -> str:
    joined = "\n".join(log_lines)
    return f"""Error log entries (JSON lines, already regex-redacted):
{joined}

The same error happened {count} time(s). Our stack-trace parser says: {error_type} at {location}.

Return exactly this JSON shape:
{{
  "summary": "one or two plain sentences: what broke, for which kind of request",
  "error_type": "{error_type}",
  "location": "file:line",
  "count": {count},
  "sample_request": {{ the request_body of one crashing request, with any personal data replaced by "[REDACTED]"; keep every other field exactly as logged }}
}}"""


REPRODUCE_SYSTEM = (
    "You are Night Shift, an AI on-call engineer. A production web app crashed. Write ONE pytest "
    "regression test that reproduces the crash. Reply with one JSON object only."
)


def reproduce_prompt(summary: dict, method: str, path: str, sample_request: dict, file_tree: List[str],
                     source_files: Dict[str, str], test_path: str, feedback: str = "") -> str:
    tree = "\n".join(f"- {p}" for p in file_tree)
    previous = f"\n## Your previous attempt did not work\n{feedback}\nWrite a different test.\n" if feedback else ""
    return f"""## Incident summary (customer data already removed)
{_j(summary)}

## The crashing request (scrubbed)
{method} {path}
{_j(sample_request)}

## Repository files
{tree}

## Source files
{_files_block(source_files)}
{previous}
## Rules
- Write the file `{test_path}`. It runs from the repository root with `python -m pytest -q {test_path}`.
- Use `from fastapi.testclient import TestClient` and `from app import app` (tests/conftest.py already puts the app on sys.path).
- Replay the crashing request above with the TestClient.
- Assert what a correct app does: the request is handled without a server error and returns HTTP 200, like the similar valid requests in tests/test_shop.py.
- The test MUST FAIL on the current code because of this bug, and PASS once the bug is fixed.
- Test only this bug. Do not import from other test files. No network, no sleeps.

Return JSON:
{{"suspected_file": "path of the file with the bug", "root_cause": "one or two sentences", "test_path": "{test_path}", "test_code": "the full test file"}}"""


FIX_SYSTEM = (
    "You are Night Shift, an AI on-call engineer. Fix the bug with the smallest safe change. "
    "Reply with one JSON object only."
)


def fix_prompt(summary: dict, root_cause: str, source_files: Dict[str, str], test_path: str, test_code: str,
               failing_output: str, previous_errors: List[str]) -> str:
    previous = ""
    if previous_errors:
        previous = "\n## Previous fix attempts that failed\n" + "\n\n".join(
            f"Attempt {i + 1}:\n{err}" for i, err in enumerate(previous_errors)
        ) + "\n"
    return f"""## Incident summary
{_j(summary)}

## Root cause (from the reproduction step)
{root_cause}

## Regression test `{test_path}` (locked: you cannot change it)
```python
{test_code}
```

## Its failing output on the current code
```
{failing_output[-3000:]}
```

## Source files
{_files_block(source_files)}
{previous}
## Rules
- Return the COMPLETE new content of every file you change (not a diff).
- Change application code only. Patches that create, modify or delete anything under tests/, any conftest.py, or test configuration are rejected automatically.
- Keep every existing behaviour and endpoint. All existing tests and the regression test must pass.
- Keep the change minimal and readable. No new dependencies.

Return JSON:
{{"explanation": "what you changed and why, in two sentences", "files": [{{"path": "relative/path.py", "new_content": "the full new file"}}]}}"""


REVIEW_SYSTEM = (
    "You are a careful senior engineer reviewing an automated hotfix before it reaches production. "
    "Be concise and specific. Reply with one JSON object only."
)


def review_prompt(root_cause: str, diff: str, test_results: str, replay: str) -> str:
    return f"""## Root cause
{root_cause}

## Diff
```diff
{diff}
```

## Test results in the sandbox
{test_results}

## Replay of the crashing request against the patched app
{replay}

Return JSON:
{{"verdict": "approve" or "concerns", "comments": ["up to 4 short, specific comments"]}}"""


REPORT_SYSTEM = "You write short, blameless incident reports in markdown. Reply with one JSON object only."


def report_prompt(incident: dict) -> str:
    return f"""Incident data (customer data already removed):
{_j(incident)}

Write the report with these sections: ## What happened, ## Impact, ## Root cause, ## Fix, ## Prevention.
Start with a one-line title (# ...). Keep it under 250 words.

Return JSON: {{"markdown": "the report"}}"""
