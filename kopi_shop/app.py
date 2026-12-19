"""Kopi Shop: a tiny kopitiam ordering app (the patient for the Night Shift demo)."""

import json
import os
import shutil
import threading
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from pricing import MENU, PROMOTIONS, PricingError, price_cart

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_LOG_PATH = BASE_DIR.parent / "logs" / "shop.log"
BOOT_ID = uuid.uuid4().hex[:8]
_log_lock = threading.Lock()

app = FastAPI(title="Kopi Shop")


def log_path() -> Path:
    return Path(os.environ.get("KOPI_LOG_PATH", str(DEFAULT_LOG_PATH)))


def log_event(level: str, event: str, **fields) -> None:
    """Append one JSON line to the shop log."""
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "level": level,
        "service": "kopi-shop",
        "event": event,
        **fields,
    }
    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, ensure_ascii=False)
    with _log_lock:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")


class CartItem(BaseModel):
    id: str
    qty: int = Field(1, ge=1, le=50)


class Customer(BaseModel):
    name: str = ""
    email: str = ""
    phone: str = ""


class CheckoutRequest(BaseModel):
    items: List[CartItem] = Field(default_factory=list)
    promo_code: Optional[str] = None
    customer: Customer = Field(default_factory=Customer)


@app.get("/")
def home():
    return FileResponse(BASE_DIR / "static" / "index.html")


@app.get("/health")
def health():
    return {"status": "ok", "boot_id": BOOT_ID}


@app.get("/menu")
def menu():
    items = [{"id": key, **value} for key, value in MENU.items()]
    promos = [{"code": code, "label": promo["label"]} for code, promo in PROMOTIONS.items()]
    return {"items": items, "promos": promos}


@app.post("/checkout")
def checkout(order: CheckoutRequest):
    request_id = uuid.uuid4().hex[:12]
    body = order.model_dump()
    started = time.perf_counter()
    try:
        receipt = price_cart(body["items"], order.promo_code)
    except PricingError as exc:
        log_event(
            "WARNING", "checkout_rejected", request_id=request_id, method="POST", path="/checkout",
            status=400, reason=str(exc), customer=body["customer"],
        )
        return JSONResponse(status_code=400, content={"error": str(exc), "request_id": request_id})
    except Exception as exc:
        log_event(
            "ERROR", "unhandled_exception", request_id=request_id, method="POST", path="/checkout",
            status=500, error_type=type(exc).__name__, message=str(exc),
            traceback=traceback.format_exc(), request_body=body,
        )
        raise

    order_id = "KS-" + uuid.uuid4().hex[:6].upper()
    log_event(
        "INFO", "order_placed", request_id=request_id, method="POST", path="/checkout", status=200,
        order_id=order_id, total_cents=receipt["total_cents"], promo_code=receipt["promo_code"],
        item_count=sum(line["qty"] for line in receipt["lines"]), customer=body["customer"],
        duration_ms=round((time.perf_counter() - started) * 1000, 2),
    )
    return {
        "order_id": order_id,
        "request_id": request_id,
        "message": f"Thank you! Order {order_id} is being prepared.",
        **receipt,
    }


@app.post("/demo/reset")
def demo_reset():
    """Demo helper: put the original code back so the demo can be rehearsed again."""
    original_dir = BASE_DIR / "original"
    restored = []
    for src in sorted(original_dir.glob("*.py")):
        dst = BASE_DIR / src.name
        if not dst.exists() or dst.read_bytes() != src.read_bytes():
            shutil.copyfile(src, dst)
            restored.append(src.name)
    removed = []
    for extra in sorted((BASE_DIR / "tests").glob("test_regression*.py")):
        extra.unlink()
        removed.append(f"tests/{extra.name}")
    log_event("INFO", "demo_reset", restored=restored, removed=removed)
    return {"restored": restored, "removed": removed}
