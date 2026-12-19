import json
import os
from pathlib import Path

from fastapi.testclient import TestClient

from app import app

client = TestClient(app)

CUSTOMER = {"name": "Test Customer", "email": "test.customer@example.com", "phone": "+65 9000 0000"}


def checkout(items, promo_code=None):
    return client.post("/checkout", json={"items": items, "promo_code": promo_code, "customer": CUSTOMER})


def test_health():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_homepage_serves_html():
    response = client.get("/")
    assert response.status_code == 200
    assert "Kopi Shop" in response.text


def test_menu_lists_four_items():
    response = client.get("/menu")
    assert response.status_code == 200
    names = [item["name"] for item in response.json()["items"]]
    assert names == ["Kopi", "Teh", "Milo", "Kaya Toast"]


def test_checkout_single_item():
    response = checkout([{"id": "kopi", "qty": 1}])
    assert response.status_code == 200
    data = response.json()
    assert data["subtotal_cents"] == 180
    assert data["total_cents"] == 180
    assert data["order_id"].startswith("KS-")


def test_checkout_multiple_items_with_qty():
    response = checkout([{"id": "teh", "qty": 2}, {"id": "kaya_toast", "qty": 1}])
    assert response.status_code == 200
    assert response.json()["total_cents"] == 2 * 170 + 250


def test_kopi10_takes_ten_percent_off_each_item():
    response = checkout([{"id": "kopi", "qty": 1}, {"id": "teh", "qty": 1}], "KOPI10")
    assert response.status_code == 200
    data = response.json()
    assert data["discount_cents"] == 18 + 17
    assert data["total_cents"] == 350 - 35


def test_xmas50_shares_discount_across_items():
    response = checkout([{"id": "kopi", "qty": 2}, {"id": "milo", "qty": 1}], "XMAS50")
    assert response.status_code == 200
    data = response.json()
    assert data["subtotal_cents"] == 580
    assert data["discount_cents"] == 290
    assert data["total_cents"] == 290


def test_promo_code_is_case_insensitive():
    response = checkout([{"id": "milo", "qty": 1}], "  kopi10 ")
    assert response.status_code == 200
    assert response.json()["promo_code"] == "KOPI10"


def test_invalid_promo_code_returns_400():
    response = checkout([{"id": "kopi", "qty": 1}], "FREEKOPI")
    assert response.status_code == 400
    assert "not valid" in response.json()["error"]


def test_unknown_item_returns_400():
    response = checkout([{"id": "bubble_tea", "qty": 1}])
    assert response.status_code == 400


def test_quantity_must_be_positive():
    response = checkout([{"id": "kopi", "qty": 0}])
    assert response.status_code == 422


def test_empty_cart_without_promo_costs_nothing():
    response = checkout([])
    assert response.status_code == 200
    data = response.json()
    assert data["lines"] == []
    assert data["total_cents"] == 0


def test_orders_are_logged_as_json_lines():
    checkout([{"id": "kopi", "qty": 1}])
    lines = Path(os.environ["KOPI_LOG_PATH"]).read_text(encoding="utf-8").strip().splitlines()
    last = json.loads(lines[-1])
    assert last["event"] == "order_placed"
    assert last["level"] == "INFO"
