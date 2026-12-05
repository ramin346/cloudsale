"""CloudDock base costs and retail prices."""

from decimal import Decimal, ROUND_HALF_UP

import hetzner
import linode
import nocthost
import vultr

LIVE_MONTHLY = {"hetzner": "EUR", "linode": "USD", "vultr": "USD", "nocthost": "USD"}


def apply_markup(offer, base):
    amount = Decimal(str(base))
    if not amount.is_finite() or not 0 < amount <= Decimal("833333333333.33"):
        raise ValueError("Invalid base price")
    precision = Decimal("0.000001") if offer.get("period") == "hourly" else Decimal("0.01")
    sale = (amount * Decimal("1.20")).quantize(precision, rounding=ROUND_HALF_UP)
    if sale <= 0:
        raise ValueError("Price below minimum")
    return {**offer, "base_price": format(amount, "f"), "price": str(sale)}


async def monthly_cost(provider, form, credential, period="monthly"):
    if provider == "hetzner":
        rows = await hetzner.catalog(credential, "server_types", name=form["server_type"])
        plan = next((item for item in rows if item["name"] == form["server_type"]), None)
        price = hetzner.regional_price(plan, form["location"]) if plan else None
        return price[0 if period == "hourly" else 1] if price else None
    if provider == "linode":
        plans, _ = await linode.region_options(form["region"])
        plan = next((item for item in plans if item["id"] == form["type"]), None)
        return linode.price(plan, form["region"])[period] if plan else None
    if provider == "vultr":
        plans, _ = await vultr.region_options(form["region"])
        plan = next((item for item in plans if item["id"] == form["plan"]), None)
        return vultr.price(plan, form["region"], period) if plan else None
    if provider == "nocthost":
        quote = await nocthost.request(credential, "POST", "/servers/quote", body=form)
        return quote.get("hourlyPrice" if period == "hourly" else "monthlyPrice") if not quote.get("refusal") else None
    return None



def order_price(offer, hours):
    if offer.get("period") != "hourly":
        return offer
    if hours not in (6, 12, 24, 48, 72, 168):
        raise ValueError("Invalid hourly duration")
    rate = Decimal(offer["price"])
    total = max(Decimal("0.01"), (rate * hours).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    return {**offer, "hours": hours, "hourly_price": str(rate), "price": str(total)}
