"""Menu and pricing rules for Kopi Shop. All money is in cents."""

MENU = {
    "kopi": {"name": "Kopi", "emoji": "☕", "price_cents": 180, "blurb": "Strong coffee, condensed milk"},
    "teh": {"name": "Teh", "emoji": "🍵", "price_cents": 170, "blurb": "Pulled milk tea"},
    "milo": {"name": "Milo", "emoji": "🥤", "price_cents": 220, "blurb": "Iced Milo dinosaur style"},
    "kaya_toast": {"name": "Kaya Toast", "emoji": "🍞", "price_cents": 250, "blurb": "Charcoal toast, kaya, butter"},
}

PROMOTIONS = {
    "KOPI10": {"kind": "percent", "value": 10, "label": "10% off every item"},
    "XMAS50": {"kind": "festive", "value": 50, "label": "Festive 50% off, shared across your order"},
}


class PricingError(ValueError):
    """Raised for input the customer can fix, like an unknown item or promo code."""


def _build_lines(items):
    lines = []
    for item in items:
        product = MENU.get(item["id"])
        if product is None:
            raise PricingError(f"Unknown menu item: {item['id']}")
        qty = int(item.get("qty", 1))
        lines.append(
            {
                "id": item["id"],
                "name": product["name"],
                "qty": qty,
                "unit_price_cents": product["price_cents"],
                "line_total_cents": product["price_cents"] * qty,
                "discount_cents": 0,
            }
        )
    return lines


def _apply_percent(lines, percent):
    for line in lines:
        line["discount_cents"] = round(line["line_total_cents"] * percent / 100)


def _apply_festive(lines, percent):
    subtotal = sum(line["line_total_cents"] for line in lines)
    discount = round(subtotal * percent / 100)
    share = discount / len(lines)
    for line in lines:
        line["discount_cents"] = min(line["line_total_cents"], round(share))


def price_cart(items, promo_code=None):
    """Price a cart. `items` is a list of {"id": str, "qty": int}."""
    lines = _build_lines(items)
    code = (promo_code or "").strip().upper()

    if code:
        promo = PROMOTIONS.get(code)
        if promo is None:
            raise PricingError(f"Promo code {code} is not valid")
        if promo["kind"] == "percent":
            _apply_percent(lines, promo["value"])
        elif promo["kind"] == "festive":
            _apply_festive(lines, promo["value"])

    subtotal = sum(line["line_total_cents"] for line in lines)
    discount = sum(line["discount_cents"] for line in lines)
    return {
        "lines": lines,
        "promo_code": code or None,
        "subtotal_cents": subtotal,
        "discount_cents": discount,
        "total_cents": subtotal - discount,
    }
