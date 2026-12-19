"""The Night Shift pipeline.

detect → scrub → sandbox → reproduce → fix → prove → review → ask → deploy → report

Safety rules enforced here:
  * The live app is only written in deploy(), which refuses to run without a human "approve".
  * Every experiment (tests, patches, replays) runs inside the Daytona sandbox.
  * The regression test is hashed once it fails correctly; patches touching tests are rejected.
  * At most MAX_FIX_ATTEMPTS fix attempts, then "Needs a human".
  * Every deploy backs up the live files first; rollback is one call away.
"""

from __future__ import annotations

import base64
import difflib
import hashlib
import json
import os
import re
import shlex
import shutil
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional, Tuple

import httpx

from . import config, llm, scrubber
from .notifier import MultiNotifier
from .sandbox import DaytonaSandbox
from .state import LOCK, Incident, IncidentStore
from .watcher import error_signature

SKIP_DIRS = {"original", "__pycache__", ".pytest_cache", ".git", ".venv", "venv", "node_modules"}
SYNC_SUFFIXES = {".py", ".txt", ".html", ".css", ".js", ".json", ".toml", ".cfg", ".ini", ".md"}
TEST_CONFIG_FILES = {"conftest.py", "pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml", "noxfile.py"}

REPLAY_SCRIPT = '''import base64, json, os, sys, tempfile
REPO = {repo!r}
os.chdir(REPO)
sys.path.insert(0, REPO)
os.environ.setdefault("KOPI_LOG_PATH", os.path.join(tempfile.gettempdir(), "nightshift_replay.log"))
request = json.loads(base64.b64decode({payload!r}).decode())
from fastapi.testclient import TestClient
from app import app
client = TestClient(app, raise_server_exceptions=False)
response = client.request(request["method"], request["path"], json=request["body"])
print("NIGHTSHIFT_REPLAY " + json.dumps({{"status": response.status_code, "body": response.text[:400]}}))
'''

HASH_SCRIPT = "import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())"


class PipelineStop(Exception):
    """Stop the pipeline and hand the incident to a human."""

    def __init__(self, step: str, message: str):
        super().__init__(message)
        self.step = step
        self.message = message


# ------------------------------------------------------------------------------------
# helpers
# ------------------------------------------------------------------------------------

def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tail(text: str, limit: int = 2000) -> str:
    text = text or ""
    return text if len(text) <= limit else "…" + text[-limit:]


def pytest_counts(output: str) -> str:
    match = re.findall(r"(\d+ (?:passed|failed|errors?))", output or "")
    return ", ".join(match) if match else "no test summary"


def live_files(shop_dir: Path) -> Dict[str, bytes]:
    files: Dict[str, bytes] = {}
    for path in sorted(shop_dir.rglob("*")):
        rel = path.relative_to(shop_dir)
        if any(part in SKIP_DIRS for part in rel.parts) or not path.is_file():
            continue
        if path.suffix not in SYNC_SUFFIXES or path.stat().st_size > 300_000:
            continue
        files[rel.as_posix()] = path.read_bytes()
    return files


def is_test_path(path: str) -> bool:
    p = PurePosixPath(path)
    return (
        (len(p.parts) > 0 and p.parts[0] in ("tests", "test"))
        or p.name.startswith("test_")
        or p.name.endswith("_test.py")
        or p.name in TEST_CONFIG_FILES
    )


def patch_path_problem(path: str) -> Optional[Tuple[str, str]]:
    """(rule, reason) if this path may not be patched, else None."""
    if not path or path.startswith("/") or "\\" in path or ".." in PurePosixPath(path).parts:
        return ("safe-paths", f"{path or '(empty)'}: unsafe path")
    if is_test_path(path):
        return ("no-test-edits", f"{path}: patches may not create, modify or delete test files")
    if PurePosixPath(path).parts[0] == "original":
        return ("safe-paths", f"{path}: the original/ backup is off limits")
    if not path.endswith(".py"):
        return ("safe-paths", f"{path}: only Python source files may change")
    return None


def make_diff(patch: Dict[str, str], originals: Dict[str, Optional[str]]) -> str:
    chunks = []
    for path, new in sorted(patch.items()):
        old = originals.get(path) or ""
        chunks.extend(difflib.unified_diff(
            old.splitlines(keepends=True), new.splitlines(keepends=True),
            fromfile=f"a/{path}" if originals.get(path) is not None else "/dev/null",
            tofile=f"b/{path}", n=3,
        ))
    return "".join(chunks)


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.nightshift.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


# ------------------------------------------------------------------------------------
# the manager: owns incidents, live writes and rollbacks
# ------------------------------------------------------------------------------------

class IncidentManager:
    def __init__(self, store: IncidentStore, notifier: MultiNotifier):
        self.store = store
        self.notifier = notifier
        self.deploy_lock = threading.Lock()

    # Called by the log watcher for every ERROR line.
    def on_log_error(self, entry: dict, raw_line: str) -> None:
        signature, location, func = error_signature(entry, config.SHOP_DIR)
        with LOCK:
            incident = self.store.find_open(signature)
            if incident is not None:
                incident.count += 1
                if len(incident.entries) < 50:
                    incident.entries.append(entry)
                    incident.raw_lines.append(raw_line)
                return
            incident = Incident(signature, entry.get("error_type") or "Error", location, func, entry, raw_line)
            self.store.add(incident)
        incident.log(f"Opened incident for {signature}")
        Pipeline(self, incident).start()

    # ---- human decisions -------------------------------------------------------
    def decide(self, incident_id: str, decision: str, by: str) -> Tuple[bool, str]:
        incident = self.store.get(incident_id)
        if incident is None:
            return False, "incident not found"
        with LOCK:
            if incident.status != "awaiting_approval" or incident.decision is not None:
                return False, f"incident is {incident.status}, not waiting for approval"
            incident.decision = {"decision": decision, "by": by or "human", "at": time.time()}
        incident.decision_event.set()
        return True, "ok"

    def dismiss(self, incident_id: str) -> Tuple[bool, str]:
        incident = self.store.get(incident_id)
        if incident is None:
            return False, "incident not found"
        if incident.status != "needs_human":
            return False, f"incident is {incident.status}"
        incident.set(status="dismissed", status_detail="Closed by a human")
        return True, "ok"

    # ---- live app --------------------------------------------------------------
    def shop_boot_id(self) -> Optional[str]:
        try:
            response = httpx.get(f"{config.SHOP_URL}/health", timeout=2)
            if response.status_code == 200:
                return str(response.json().get("boot_id"))
        except Exception:
            return None
        return None

    def deploy_files(self, incident: Incident, files: Dict[str, str]) -> dict:
        """Back up, then write approved files into the live shop folder."""
        with LOCK:
            approved = bool(incident.decision and incident.decision.get("decision") == "approve")
        if not approved:
            incident.add_guard("human-approval", "Blocked a deploy that had no human approval")
            raise PipelineStop("deploy", "Refusing to touch the live app without human approval")

        with self.deploy_lock:
            shop_dir = config.SHOP_DIR
            backup_dir = config.BACKUP_DIR / incident.id
            manifest = {"incident": incident.id, "created_at": time.time(), "files": []}
            for rel in files:
                target = (shop_dir / rel).resolve()
                if shop_dir not in target.parents:
                    raise PipelineStop("deploy", f"{rel} is outside the shop folder")
                existed = target.exists()
                if existed:
                    (backup_dir / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target, backup_dir / rel)
                manifest["files"].append({"path": rel, "existed": existed})
            backup_dir.mkdir(parents=True, exist_ok=True)
            (backup_dir / "manifest.json").write_text(json.dumps(manifest, indent=2))

            boot_before = self.shop_boot_id()
            for rel, content in files.items():
                atomic_write(shop_dir / rel, content.encode("utf-8"))

        deploy = {
            "files": [f["path"] for f in manifest["files"]],
            "new_files": [f["path"] for f in manifest["files"] if not f["existed"]],
            "backup_dir": str(backup_dir.relative_to(config.ROOT)),
            "deployed_at": time.time(),
            "boot_before": boot_before,
            "rolled_back_at": None,
        }
        incident.set(deploy=deploy)
        return deploy

    def wait_for_reload(self, boot_before: Optional[str], timeout: float = 20) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            boot = self.shop_boot_id()
            if boot and boot != boot_before:
                return True
            time.sleep(0.3)
        return False

    def live_replay(self, incident: Incident, label: str) -> dict:
        url = f"{config.SHOP_URL}{incident.path}"
        status, body = None, ""
        for _ in range(4):
            try:
                response = httpx.request(incident.method, url, json=incident.sample_request,
                                         headers={"X-Night-Shift": "health-check"}, timeout=10)
                status, body = response.status_code, response.text[:400]
                break
            except Exception as exc:
                body = f"could not reach the shop: {exc}"
                time.sleep(1)
        return incident.add_replay(label, status, body, target="live")

    def rollback(self, incident: Incident, automatic: bool = False) -> Tuple[bool, str]:
        backup_dir = config.BACKUP_DIR / incident.id
        manifest_path = backup_dir / "manifest.json"
        if not manifest_path.exists():
            return False, "no backup for this incident"
        with LOCK:
            if incident.deploy.get("rolled_back_at"):
                return False, "already rolled back"
        with self.deploy_lock:
            manifest = json.loads(manifest_path.read_text())
            for item in manifest["files"]:
                target = config.SHOP_DIR / item["path"]
                if item["existed"]:
                    atomic_write(target, (backup_dir / item["path"]).read_bytes())
                elif target.exists():
                    target.unlink()
        with LOCK:
            incident.deploy["rolled_back_at"] = time.time()
            incident.deploy["rollback_automatic"] = automatic
            if not automatic:
                incident.status = "rolled_back"
                incident.status_detail = "Rolled back by a human: the original code is live again"
        incident.log("↩ Rolled back the live app" + (" automatically" if automatic else ""))
        return True, "ok"


# ------------------------------------------------------------------------------------
# one pipeline run per incident
# ------------------------------------------------------------------------------------

class Pipeline(threading.Thread):
    def __init__(self, manager: IncidentManager, incident: Incident):
        super().__init__(daemon=True, name=f"pipeline-{incident.id}")
        self.m = manager
        self.inc = incident
        self.sb: Optional[DaytonaSandbox] = None
        self.repo = ""
        self.live: Dict[str, bytes] = {}
        self.current = "detect"
        self.guard = lambda text: text
        self.repro_output = ""
        self.replay_script_written = False

    # ---- control flow ---------------------------------------------------------
    def begin(self, key: str, detail: str) -> None:
        self.current = key
        self.inc.step(key, "running", detail)

    def run(self) -> None:
        try:
            self.execute()
        except PipelineStop as stop:
            self.hand_over(stop.step, stop.message)
        except Exception as exc:
            traceback.print_exc()
            self.hand_over(self.current, f"Unexpected error: {exc}")
        finally:
            self.delete_sandbox()

    def execute(self) -> None:
        inc = self.inc
        inc.step("detect", "done", f"{inc.error_type} at {inc.location} · {inc.method} {inc.path}")
        self.live = live_files(config.SHOP_DIR)

        # The sandbox needs only code, never logs, so it boots while the logs are scrubbed.
        with ThreadPoolExecutor(max_workers=1) as pool:
            sandbox_job = pool.submit(self.step_sandbox)
            try:
                self.step_scrub()
            finally:
                sandbox_error = sandbox_job.exception()
        if sandbox_error is not None:
            raise sandbox_error

        self.step_reproduce()
        self.step_fix_and_prove()
        self.step_review()
        self.delete_sandbox()
        approved = self.step_ask()
        if approved:
            self.step_deploy()
        else:
            inc.step("deploy", "skipped", "Rejected by a human: the live app was not touched")
            inc.set(status="rejected", status_detail="Fix rejected by a human. Nothing was deployed.")
        self.step_report()

    def hand_over(self, step: str, message: str) -> None:
        inc = self.inc
        inc.step(step, "failed", message)
        with LOCK:
            for key, value in inc.steps.items():
                if value["state"] in ("pending", "running", "waiting"):
                    value["state"] = "skipped"
            inc.status = "needs_human"
            inc.status_detail = message
        try:
            md = self.fallback_report(self.report_data())
            self.save_report(md)
        except Exception as exc:
            inc.log(f"Could not write the report: {exc}")
        self.m.notifier.notify_team({
            "kind": "needs_human", "incident_id": inc.id, "title": inc.title, "reason": message,
            "dashboard_url": config.DASHBOARD_URL,
        })

    def delete_sandbox(self) -> None:
        if self.sb is None:
            return
        sandbox, self.sb = self.sb, None
        try:
            sandbox.delete()
            with LOCK:
                self.inc.sandbox["deleted"] = True
            self.inc.log("🧹 Sandbox deleted")
        except Exception as exc:
            self.inc.log(f"Could not delete sandbox {sandbox.id}: {exc}")

    # ---- step 2: scrub ---------------------------------------------------------
    def step_scrub(self) -> None:
        inc = self.inc
        provider = "Nosana" if config.nosana_configured() else "fallback"
        inc.step("scrub", "running", f"Regex redaction, then {provider} model…")
        time.sleep(0.5)  # let a burst of identical crashes land so the count is right
        with LOCK:
            entries = list(inc.entries)
            count = inc.count
        personal = scrubber.collect_personal_values(entries)
        self.guard = scrubber.make_guard(
            personal, lambda n: inc.add_guard("scrub", f"Blocked {n} personal value(s) from leaving this machine")
        )
        result = scrubber.scrub_incident(entries, inc.error_type, inc.location, count, self.guard)
        result["pii_values"] = sorted(personal)
        inc.set(scrub=result, summary=result["summary"], sample_request=result["summary"]["sample_request"])
        counts = result["counts"]
        removed = ", ".join(f"{n} {kind}" for kind, n in sorted(counts.items())) or "nothing to remove"
        label = result["provider"] + (f" ({result['model']})" if result["model"] else "")
        if result["fallback"]:
            label += " · fallback"
        inc.step("scrub", "done", f"{label} · removed {removed}")

    # ---- step 3: sandbox ---------------------------------------------------------
    def step_sandbox(self) -> None:
        inc = self.inc
        inc.step("sandbox", "running", "Creating a Daytona sandbox…")
        sandbox = DaytonaSandbox()
        self.sb = sandbox
        try:
            sandbox.create()
        except Exception as exc:
            raise PipelineStop("sandbox", str(exc))
        inc.set(sandbox={"id": sandbox.id, "api": sandbox.api, "deleted": False})
        inc.step("sandbox", "running", f"Sandbox {sandbox.id[:12]} is up (Daytona {sandbox.api}) · getting the code…")
        self.repo = self.checkout_code()

        inc.step("sandbox", "running", "Installing requirements…")
        pip = f"{sandbox.python} -m pip install -q --disable-pip-version-check -r requirements.txt"
        install = sandbox.run(f"{pip} || {pip} --user || {pip} --user --break-system-packages",
                              cwd=self.repo, timeout=480)
        if install.exit_code != 0:
            raise PipelineStop("sandbox", f"pip install failed in the sandbox: {tail(install.output, 400)}")

        command = f"{sandbox.python} -m pytest -q -p no:cacheprovider"
        baseline = sandbox.run(command, cwd=self.repo, timeout=300)
        inc.add_test("Baseline: existing tests on the current code", "pytest -q", baseline.exit_code, baseline.output)
        if baseline.exit_code != 0:
            raise PipelineStop("sandbox", "The existing tests already fail in a clean sandbox, so a fix "
                                          "could not be told apart from a regression.")
        inc.step("sandbox", "done", f"Sandbox {sandbox.id[:12]} · existing tests: {pytest_counts(baseline.output)} ✅")

    def checkout_code(self) -> str:
        sb, inc = self.sb, self.inc
        clone_dir = sb.path("repo")
        root = None
        source = ""
        if config.SHOP_REPO_URL:
            cloned = sb.clone(config.SHOP_REPO_URL, clone_dir)
            if cloned.exit_code == 0:
                subdir = config.SHOP_REPO_SUBDIR
                if not subdir:
                    probe = sb.run(f"test -f {clone_dir}/app.py && echo AT_ROOT || "
                                   f"(test -f {clone_dir}/kopi_shop/app.py && echo IN_KOPI_SHOP)", timeout=30)
                    subdir = "" if "AT_ROOT" in probe.output else ("kopi_shop" if "IN_KOPI_SHOP" in probe.output else None)
                if subdir is not None:
                    root = clone_dir + (f"/{subdir}" if subdir else "")
                    source = f"git clone {config.SHOP_REPO_URL}" + (f" ({subdir}/)" if subdir else "")
                else:
                    inc.log("Cloned the repo but found no app.py; uploading the live code instead")
            else:
                inc.log(f"git clone failed ({tail(cloned.output, 200)}); uploading the live code instead")

        if root is None:
            root = sb.path("shop")
            sb.write_files({f"{root}/{rel}": data for rel, data in self.live.items()})
            synced = sorted(self.live)
            source = "uploaded a snapshot of the live code (no repo)" if not config.SHOP_REPO_URL else \
                "uploaded a snapshot of the live code (clone failed)"
        else:
            # Make the sandbox match what is actually running, in case the repo is behind.
            listing = sb.run("find . -type f -not -path './.git/*' -exec sha256sum {} +", cwd=root, timeout=60)
            remote = {}
            for line in listing.output.splitlines():
                parts = line.split(maxsplit=1)
                if len(parts) == 2 and len(parts[0]) == 64:
                    remote[parts[1].strip().removeprefix("./")] = parts[0]
            synced = sorted(rel for rel, data in self.live.items() if remote.get(rel) != sha256(data))
            if synced:
                sb.write_files({f"{root}/{rel}": self.live[rel] for rel in synced})
        with LOCK:
            inc.sandbox.update({"source": source, "synced": synced, "repo": root})
        return root

    # ---- step 4: reproduce -------------------------------------------------------
    def source_files_for_llm(self) -> Dict[str, str]:
        return {
            path: data.decode("utf-8", errors="replace")
            for path, data in sorted(self.live.items())
            if path.endswith(".py") or path == "requirements.txt"
        }

    def step_reproduce(self) -> None:
        inc, sb = self.inc, self.sb
        self.begin("reproduce", f"Asking {config.BRAIN_LABEL} for a regression test…")
        test_path = "tests/test_regression.py"
        if test_path in self.live:
            test_path = f"tests/test_regression_{inc.id.replace('-', '_')}.py"
        feedback = ""
        for attempt in range(1, config.MAX_REPRO_TRIES + 1):
            inc.step("reproduce", "running", f"Try {attempt}/{config.MAX_REPRO_TRIES}: {config.BRAIN_LABEL} is writing a regression test…")
            try:
                answer = llm.brain().ask(
                    llm.REPRODUCE_SYSTEM,
                    llm.reproduce_prompt(inc.summary, inc.method, inc.path, inc.sample_request,
                                         sorted(self.live), self.source_files_for_llm(), test_path, feedback),
                    max_tokens=3000, guard=self.guard,
                )
            except llm.LLMError as exc:
                if attempt == config.MAX_REPRO_TRIES:
                    raise PipelineStop("reproduce", str(exc))
                feedback = f"Your reply could not be used: {exc}"
                continue
            code = str(answer.get("test_code") or "")
            if not code.strip():
                feedback = "test_code was empty."
                continue
            if not code.endswith("\n"):
                code += "\n"
            sb.write(f"{self.repo}/{test_path}", code.encode("utf-8"))
            command = f"{sb.python} -m pytest -q -p no:cacheprovider {test_path}"
            result = sb.run(command, cwd=self.repo, timeout=180)
            reproduced = result.exit_code == 1 and (inc.error_type in result.output or "500" in result.output)
            inc.add_test(f"Regression test, try {attempt}: must FAIL on the current code",
                         f"pytest -q {test_path}", result.exit_code, result.output, expect="fail")
            if reproduced:
                self.repro_output = result.output
                inc.set(
                    regression={"path": test_path, "code": code, "sha256": sha256(code.encode("utf-8")),
                                "locked_at": time.time(), "verified": 0, "try": attempt},
                    root_cause=str(answer.get("root_cause") or ""),
                    suspected_file=str(answer.get("suspected_file") or ""),
                )
                break
            if result.exit_code == 0:
                reason = "The test PASSED on the buggy code, so it does not reproduce the bug."
            elif result.exit_code == 1:
                reason = f"The test failed, but not because of the {inc.error_type} / HTTP 500 crash."
            else:
                reason = f"pytest could not run the test (exit code {result.exit_code})."
            feedback = f"{reason}\nOutput:\n{tail(result.output, 2000)}"
            inc.log(f"Regression test try {attempt} did not reproduce the bug: {reason}")
        else:
            raise PipelineStop("reproduce", f"Could not reproduce the bug in {config.MAX_REPRO_TRIES} tries.")

        before = self.replay_in_sandbox("Crashing request on the current code")
        status = before["status"]
        inc.step("reproduce", "done",
                 f"Regression test fails 🔴 ({inc.error_type}) · replay on current code: "
                 f"{'💥' if not before['ok'] else ''} HTTP {status} · test locked 🔒 {inc.regression['sha256'][:10]}")

    # ---- steps 5 + 6: fix and prove ----------------------------------------------
    def validate_patch(self, files) -> Tuple[Dict[str, str], List[Tuple[str, str]]]:
        patch: Dict[str, str] = {}
        problems: List[Tuple[str, str]] = []
        if not isinstance(files, list):
            return patch, [("format", "`files` must be a list of {path, new_content}")]
        prefixes = [p for p in (config.SHOP_REPO_SUBDIR, "kopi_shop", "repo") if p]
        for item in files:
            if not isinstance(item, dict):
                problems.append(("format", "each file must be an object with path and new_content"))
                continue
            path = str(item.get("path") or "").strip().removeprefix("./")
            for prefix in prefixes:
                if path.startswith(prefix + "/") and path not in self.live and path[len(prefix) + 1:] in self.live:
                    path = path[len(prefix) + 1:]
            problem = patch_path_problem(path)
            if problem:
                problems.append(problem)
                continue
            content = item.get("new_content")
            if not isinstance(content, str) or not content.strip():
                problems.append(("no-test-edits" if is_test_path(path) else "format",
                                 f"{path}: empty content (deleting files is not allowed)"))
                continue
            if not content.endswith("\n"):
                content += "\n"
            original = self.live.get(path)
            if original is not None and original.decode("utf-8", errors="replace") == content:
                continue
            try:
                compile(content, path, "exec")
            except SyntaxError as exc:
                problems.append(("format", f"{path}: syntax error on line {exc.lineno}: {exc.msg}"))
                continue
            patch[path] = content
        return patch, problems

    def verify_regression_lock(self) -> None:
        inc, sb = self.inc, self.sb
        reg = inc.regression
        path = f"{self.repo}/{reg['path']}"
        result = sb.run(f"{sb.python} -c {shlex.quote(HASH_SCRIPT)} {shlex.quote(path)}", timeout=30)
        remote = result.output.strip().splitlines()[-1] if result.output.strip() else ""
        if remote != reg["sha256"]:
            inc.add_guard("locked-test", "The regression test changed inside the sandbox; restored the locked copy")
            sb.write(path, reg["code"].encode("utf-8"))
        with LOCK:
            reg["verified"] = reg.get("verified", 0) + 1

    def step_fix_and_prove(self) -> None:
        inc, sb = self.inc, self.sb
        self.begin("fix", f"{config.BRAIN_LABEL} is writing a fix…")
        originals = {path: data.decode("utf-8", errors="replace") for path, data in self.live.items()}
        previous_errors: List[str] = []
        failing_output = self.repro_output
        touched: set = set()

        for attempt in range(1, config.MAX_FIX_ATTEMPTS + 1):
            inc.set(fix_attempts=attempt)
            inc.step("fix", "running", f"Attempt {attempt}/{config.MAX_FIX_ATTEMPTS}: {config.BRAIN_LABEL} is writing a fix…")
            try:
                answer = llm.brain().ask(
                    llm.FIX_SYSTEM,
                    llm.fix_prompt(inc.summary, inc.root_cause, self.source_files_for_llm(),
                                   inc.regression["path"], inc.regression["code"], failing_output, previous_errors),
                    max_tokens=8000, guard=self.guard,
                )
            except llm.LLMError as exc:
                previous_errors.append(f"(no usable answer: {exc})")
                inc.log(f"Fix attempt {attempt}: {exc}")
                continue

            patch, problems = self.validate_patch(answer.get("files"))
            if problems:
                for rule, message in problems:
                    if rule in ("no-test-edits", "safe-paths"):
                        inc.add_guard(rule, f"Rejected patch: {message}")
                previous_errors.append("Patch rejected: " + "; ".join(message for _, message in problems))
                inc.add_test(f"Fix attempt {attempt}: patch rejected before running", "(safety check)", 1,
                             "\n".join(message for _, message in problems))
                continue
            if not patch:
                previous_errors.append("The patch did not change any file.")
                continue

            # Undo files an earlier attempt changed but this one does not.
            for path in touched - set(patch):
                if originals.get(path) is not None:
                    sb.write(f"{self.repo}/{path}", originals[path].encode("utf-8"))
                else:
                    sb.remove(f"{self.repo}/{path}")
            sb.write_files({f"{self.repo}/{path}": content.encode("utf-8") for path, content in patch.items()})
            touched |= set(patch)
            self.verify_regression_lock()

            command = f"{sb.python} -m pytest -q -p no:cacheprovider"
            result = sb.run(command, cwd=self.repo, timeout=300)
            inc.add_test(f"Fix attempt {attempt}: full suite + regression test", "pytest -q",
                         result.exit_code, result.output)
            if result.exit_code != 0:
                failing_output = result.output
                previous_errors.append(f"You changed {', '.join(sorted(patch))}. Tests failed:\n{tail(result.output, 2500)}")
                continue

            diff = make_diff(patch, {p: originals.get(p) for p in patch})
            inc.set(patch=patch, originals={p: originals.get(p) for p in patch}, diff=diff,
                    explanation=str(answer.get("explanation") or ""))
            inc.step("fix", "done", f"Attempt {attempt}/{config.MAX_FIX_ATTEMPTS}: {pytest_counts(result.output)} 🟢 "
                                    f"· changed {', '.join(sorted(patch))}")

            self.begin("prove", "Replaying the crashing request against the patched app…")
            after = self.replay_in_sandbox("Crashing request on the patched code")
            if after["ok"]:
                inc.step("prove", "done", f"Crashing request replayed: ✅ {after['status']}")
                return
            inc.step("prove", "failed", f"Replay still returns HTTP {after['status']}")
            previous_errors.append(f"Tests passed, but replaying the crashing request still returned "
                                   f"HTTP {after['status']}: {after['body'][:300]}")
            self.current = "fix"
            inc.step("fix", "running", "Replay failed; trying again…")

        raise PipelineStop("fix", f"No working fix after {config.MAX_FIX_ATTEMPTS} attempts. Needs a human 🧑‍💻")

    def replay_in_sandbox(self, label: str) -> dict:
        inc, sb = self.inc, self.sb
        script_path = sb.path("nightshift_replay.py")  # outside the repo, so it is never part of a patch
        if not self.replay_script_written:
            payload = base64.b64encode(json.dumps(
                {"method": inc.method, "path": inc.path, "body": inc.sample_request}).encode()).decode()
            sb.write(script_path, REPLAY_SCRIPT.format(repo=self.repo, payload=payload).encode("utf-8"))
            self.replay_script_written = True
        result = sb.run(f"{sb.python} {script_path}", cwd=self.repo, timeout=120)
        status, body = None, tail(result.output, 400)
        for line in result.output.splitlines():
            if line.startswith("NIGHTSHIFT_REPLAY "):
                data = json.loads(line[len("NIGHTSHIFT_REPLAY "):])
                status, body = data["status"], data["body"]
        return inc.add_replay(label, status, body, target="sandbox")

    # ---- step 7: review ------------------------------------------------------------
    def step_review(self) -> None:
        inc = self.inc
        self.begin("review", f"{config.BRAIN_LABEL} is reviewing the diff…")
        with LOCK:
            tests = [f"- {t['title']}: exit {t['exit_code']} ({pytest_counts(t['output'])})" for t in inc.tests]
            replays = [f"- {r['label']}: HTTP {r['status']}" for r in inc.replays]
        try:
            answer = llm.brain().ask(
                llm.REVIEW_SYSTEM,
                llm.review_prompt(inc.root_cause, inc.diff, "\n".join(tests), "\n".join(replays)),
                max_tokens=900, guard=self.guard,
            )
            verdict = "approve" if str(answer.get("verdict", "")).lower().startswith("approve") else "concerns"
            comments = [str(c) for c in (answer.get("comments") or []) if str(c).strip()][:6]
        except llm.LLMError as exc:
            verdict, comments = "concerns", [f"Automated review unavailable ({exc}). Please read the diff yourself."]
        inc.set(review={"verdict": verdict, "comments": comments})
        icon = "👍 approve" if verdict == "approve" else "⚠️ concerns"
        inc.step("review", "done", f"Reviewer verdict: {icon}" + (f" · {comments[0]}" if comments else ""))

    # ---- step 8: ask -----------------------------------------------------------------
    def step_ask(self) -> bool:
        inc = self.inc
        self.begin("ask", "Sending the incident report to the team…")
        with LOCK:
            last_suite = next((t for t in reversed(inc.tests) if t["passed"]), None)
            patched = next((r for r in reversed(inc.replays) if r["target"] == "sandbox"), None)
            report = {
                "kind": "approval",
                "incident_id": inc.id,
                "title": inc.title,
                "summary": inc.summary.get("summary", ""),
                "count": inc.count,
                "root_cause": inc.root_cause,
                "explanation": inc.explanation,
                "diff": inc.diff,
                "changed_files": sorted(inc.patch),
                "new_test": inc.regression.get("path"),
                "tests": {"passed": pytest_counts(last_suite["output"]) if last_suite else "?"},
                "replay_status": patched["status"] if patched else None,
                "review_verdict": (inc.review or {}).get("verdict"),
                "review_comments": (inc.review or {}).get("comments", []),
                "fix_attempts": inc.fix_attempts,
                "dashboard_url": config.DASHBOARD_URL,
            }
            inc.status = "awaiting_approval"
            inc.status_detail = "Waiting for a human to approve the fix"
        results = self.m.notifier.notify_team(report)
        inc.set(notifications=results)
        def mark(r: dict) -> str:
            if r.get("ok"):
                return "✅ sent"
            if r.get("queued"):
                return "📬 queued for the room"
            return "(stub)" if r.get("stub") else "❌ failed"
        channels = " · ".join(f"{r['channel']} {mark(r)}" for r in results)
        inc.step("ask", "waiting", f"Waiting for a human… {channels}")
        asked_at = time.time()
        inc.decision_event.wait()
        decision = inc.decision or {}
        waited = round(time.time() - asked_at)
        if decision.get("decision") == "approve":
            inc.step("ask", "done", f"✅ Approved by {decision.get('by')} after {waited}s")
            return True
        inc.step("ask", "done", f"❌ Rejected by {decision.get('by')} after {waited}s")
        return False

    # ---- step 9: deploy ----------------------------------------------------------------
    def step_deploy(self) -> None:
        inc = self.inc
        self.begin("deploy", "Backing up the live files…")
        inc.set(status="deploying", status_detail="Deploying the approved fix")
        files = dict(inc.patch)
        files[inc.regression["path"]] = inc.regression["code"]  # ship the regression test with the fix
        deploy = self.m.deploy_files(inc, files)
        inc.step("deploy", "running", f"Wrote {', '.join(deploy['files'])} · waiting for uvicorn --reload…")
        reloaded = self.m.wait_for_reload(deploy["boot_before"])
        if not reloaded:
            inc.log("Did not see the shop restart; health-checking anyway")
        health = self.m.live_replay(inc, "Crashing request on the LIVE app after deploy")
        if not health["ok"]:
            self.m.rollback(inc, automatic=True)
            raise PipelineStop("deploy", f"Health check failed (HTTP {health['status']}): rolled back automatically. "
                                         f"{health['body'][:200]}")
        now = time.time()
        inc.set(resolved_at=now, status="resolved",
                status_detail=f"Resolved in {round(now - inc.started_at)}s, nobody woke up.")
        inc.step("deploy", "done", f"Live replay: ✅ HTTP {health['status']} · backup in {deploy['backup_dir']}/")

    # ---- step 10: report ---------------------------------------------------------------
    def report_data(self) -> dict:
        inc = self.inc
        with LOCK:
            return {
                "title": inc.title,
                "status": inc.status,
                "error_type": inc.error_type,
                "location": inc.location,
                "affected_requests": inc.count,
                "summary": inc.summary.get("summary", ""),
                "root_cause": inc.root_cause,
                "fix": inc.explanation,
                "changed_files": sorted(inc.patch),
                "regression_test": inc.regression.get("path"),
                "diff": inc.diff[:4000],
                "tests": [f"{t['title']}: {'pass' if t['passed'] else 'fail'} ({pytest_counts(t['output'])})"
                          for t in inc.tests],
                "replays": [f"{r['label']}: HTTP {r['status']}" for r in inc.replays],
                "review": inc.review,
                "decision": {k: v for k, v in (inc.decision or {}).items() if k != "at"},
                "time_to_resolve_seconds": round(inc.resolved_at - inc.started_at) if inc.resolved_at else None,
                "safety_events": [g["message"] for g in inc.guards],
                "status_detail": inc.status_detail,
            }

    def fallback_report(self, data: dict) -> str:
        lines = [
            f"# Incident {self.inc.id}: {data['title']}",
            "",
            "## What happened",
            data["summary"] or "-",
            "",
            "## Impact",
            f"{data['affected_requests']} request(s) failed with HTTP 500. Status: **{data['status']}**. {data['status_detail']}",
            "",
            "## Root cause",
            data["root_cause"] or "Not established yet.",
            "",
            "## Fix",
            (data["fix"] or "No fix deployed.") + (f" Files: {', '.join(data['changed_files'])}." if data["changed_files"] else ""),
            "",
            "## Evidence",
        ]
        lines += [f"- {t}" for t in data["tests"]] + [f"- {r}" for r in data["replays"]]
        lines += [
            "",
            "## Prevention",
            f"- Keep the regression test `{data['regression_test']}`." if data["regression_test"] else "- Add a regression test.",
            "- Validate edge cases (like empty carts) before applying promotions.",
        ]
        return "\n".join(lines) + "\n"

    def save_report(self, markdown: str) -> None:
        config.REPORT_DIR.mkdir(parents=True, exist_ok=True)
        path = config.REPORT_DIR / f"{self.inc.id}.md"
        path.write_text(markdown, encoding="utf-8")
        self.inc.set(report_md=markdown, report_path=str(path.relative_to(config.ROOT)))

    def step_report(self) -> None:
        inc = self.inc
        self.begin("report", f"{config.BRAIN_LABEL} is writing the incident report…")
        data = self.report_data()
        try:
            answer = llm.brain().ask(llm.REPORT_SYSTEM, llm.report_prompt(data), max_tokens=1500, guard=self.guard)
            markdown = str(answer.get("markdown") or "").strip()
            if not markdown:
                raise llm.LLMError("empty report")
            source = config.BRAIN_LABEL
        except Exception as exc:
            inc.log(f"Report fallback: {exc}")
            markdown, source = self.fallback_report(data), "template"
        markdown = self.guard(markdown)
        self.save_report(markdown)
        cleaned = " · sandbox deleted 🧹" if inc.sandbox.get("deleted") else ""
        inc.step("report", "done", f"Saved {inc.report_path} ({source}){cleaned}")
        if inc.status == "resolved":
            self.m.notifier.notify_team({
                "kind": "resolved", "incident_id": inc.id, "title": inc.title, "elapsed": round(inc.elapsed()),
                "approved_by": (inc.decision or {}).get("by"), "report_url": f"{config.DASHBOARD_URL}/api/incidents/{inc.id}/report.md",
            })
