"""All settings, read once from .env at the project root."""

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _str(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _bool(name: str, default: bool) -> bool:
    value = _str(name)
    if not value:
        return default
    return value.lower() in ("1", "true", "yes", "on")


# --- Sponsors ---------------------------------------------------------------
DAYTONA_API_KEY = _str("DAYTONA_API_KEY")
DAYTONA_API = _str("DAYTONA_API", "auto").lower()  # auto | v2 | v0
DAYTONA_IMAGE = _str("DAYTONA_IMAGE")  # blank = Daytona's default image
DAYTONA_FALLBACK_IMAGE = _str("DAYTONA_FALLBACK_IMAGE", "python:3.12")

# Which model writes tests, fixes, reviews and reports: qwen (Qwen Cloud) or claude (Anthropic API)
LLM_PROVIDER = _str("LLM_PROVIDER", "qwen").lower()
ANTHROPIC_API_KEY = _str("ANTHROPIC_API_KEY")
CLAUDE_MODEL = _str("CLAUDE_MODEL", "claude-sonnet-5-5")
BRAIN_LABEL = "Claude" if LLM_PROVIDER == "claude" else "Qwen"

QWEN_BASE_URL = _str("QWEN_BASE_URL")
QWEN_API_KEY = _str("QWEN_API_KEY")
QWEN_MODEL = _str("QWEN_MODEL")

NOSANA_BASE_URL = _str("NOSANA_BASE_URL")
NOSANA_API_KEY = _str("NOSANA_API_KEY")
NOSANA_MODEL = _str("NOSANA_MODEL")
USE_NOSANA = _bool("USE_NOSANA", True)

ALOOK_ENABLED = _bool("ALOOK_ENABLED", False)
ALOOK_ROOM = _str("ALOOK_ROOM")
ALOOK_API_KEY = _str("ALOOK_API_KEY")

# --- The patient ------------------------------------------------------------
SHOP_REPO_URL = _str("SHOP_REPO_URL")
SHOP_REPO_SUBDIR = _str("SHOP_REPO_SUBDIR").strip("/")  # blank = auto-detect
SHOP_DIR = Path(_str("SHOP_DIR", str(ROOT / "kopi_shop"))).resolve()
SHOP_URL = _str("SHOP_URL", "http://127.0.0.1:8001").rstrip("/")
SHOP_LOG_PATH = Path(_str("SHOP_LOG_PATH", str(ROOT / "logs" / "shop.log"))).resolve()

# --- Night Shift itself -----------------------------------------------------
DASHBOARD_URL = _str("DASHBOARD_URL", "http://localhost:8000").rstrip("/")
BACKUP_DIR = ROOT / "backups"
REPORT_DIR = ROOT / "reports"
POLL_SECONDS = 2.0
MAX_REPRO_TRIES = 2
MAX_FIX_ATTEMPTS = 3


def qwen_configured() -> bool:
    return bool(QWEN_BASE_URL and QWEN_API_KEY and QWEN_MODEL)


def claude_configured() -> bool:
    return bool(ANTHROPIC_API_KEY and CLAUDE_MODEL)


def brain_configured() -> bool:
    return claude_configured() if LLM_PROVIDER == "claude" else qwen_configured()


def brain_model() -> str:
    return CLAUDE_MODEL if LLM_PROVIDER == "claude" else QWEN_MODEL


def nosana_configured() -> bool:
    return bool(USE_NOSANA and NOSANA_BASE_URL and NOSANA_MODEL)


def daytona_configured() -> bool:
    return bool(DAYTONA_API_KEY)
