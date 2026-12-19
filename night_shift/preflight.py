"""Check every connection before the demo:  python -m night_shift.preflight

It also warms up Daytona (the first sandbox can be slow), so run it a few minutes before you present.
"""

from __future__ import annotations

import sys
import time

import httpx

from . import config, llm
from .agent import live_files, pytest_counts
from .sandbox import DaytonaSandbox

results = []


def check(name, fn):
    started = time.time()
    print(f"… {name}", flush=True)
    try:
        detail = fn()
        results.append((True, name, detail, time.time() - started))
        print(f"✅ {name} ({time.time() - started:.1f}s): {detail}", flush=True)
    except Exception as exc:
        results.append((False, name, str(exc), time.time() - started))
        print(f"❌ {name} ({time.time() - started:.1f}s): {exc}", flush=True)


def brain():
    answer = llm.brain().ask("Reply with one JSON object only.", 'Return {"ok": true, "model": "<your name>"}', max_tokens=60)
    return f"{config.brain_model()} answered {answer}"


def nosana():
    if not config.nosana_configured():
        raise RuntimeError(f"not configured (USE_NOSANA / NOSANA_BASE_URL / NOSANA_MODEL): {config.BRAIN_LABEL} will be the fallback")
    answer = llm.nosana().ask("Reply with one JSON object only.", 'Return {"ok": true}', max_tokens=40)
    return f"{config.NOSANA_MODEL} answered {answer}"


def shop():
    response = httpx.get(f"{config.SHOP_URL}/health", timeout=3)
    return f"{config.SHOP_URL} is up (boot {response.json().get('boot_id')})"


def daytona():
    sandbox = DaytonaSandbox()
    try:
        sandbox.create()
        steps = [f"sandbox {sandbox.id} via SDK {sandbox.api}, python={sandbox.python}"]
        repo = None
        if config.SHOP_REPO_URL:
            cloned = sandbox.clone(config.SHOP_REPO_URL, sandbox.path("repo"))
            if cloned.exit_code != 0:
                raise RuntimeError(f"git clone failed: {cloned.output[-300:]}")
            sub = config.SHOP_REPO_SUBDIR
            if not sub:
                probe = sandbox.run(f"test -f {sandbox.path('repo')}/app.py && echo AT_ROOT || echo SUB", timeout=30)
                sub = "" if "AT_ROOT" in probe.output else "kopi_shop"
            repo = sandbox.path("repo", sub)
            steps.append(f"cloned ({sub or 'root'})")
        else:
            repo = sandbox.path("shop")
            sandbox.write_files({f"{repo}/{rel}": data for rel, data in live_files(config.SHOP_DIR).items()})
            steps.append("uploaded live code (SHOP_REPO_URL not set)")
        pip = f"{sandbox.python} -m pip install -q --disable-pip-version-check -r requirements.txt"
        install = sandbox.run(f"{pip} || {pip} --user || {pip} --user --break-system-packages", cwd=repo, timeout=480)
        if install.exit_code != 0:
            raise RuntimeError(f"pip install failed: {install.output[-300:]}")
        tests = sandbox.run(f"{sandbox.python} -m pytest -q -p no:cacheprovider", cwd=repo, timeout=300)
        steps.append(f"pytest: {pytest_counts(tests.output)} (exit {tests.exit_code})")
        return " · ".join(steps)
    finally:
        sandbox.delete()


if __name__ == "__main__":
    print("Night Shift preflight\n")
    check("Kopi Shop running", shop)
    check(f"{config.BRAIN_LABEL} ({config.LLM_PROVIDER})", brain)
    check("Nosana", nosana)
    check("Daytona sandbox: create, clone, install, test, delete", daytona)
    print("\nAlook: stub (see AlookNotifier in night_shift/notifier.py)")
    failed = [r for r in results if not r[0]]
    print("\nAll good. Break something!" if not failed else f"\n{len(failed)} check(s) need attention.")
    sys.exit(1 if failed else 0)
