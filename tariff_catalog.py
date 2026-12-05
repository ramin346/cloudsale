"""Catalog choices for the guided tariff editor."""

import hetzner
import linode
import nocthost
import vultr


async def regions(provider, token):
    if provider == "hetzner":
        rows = await hetzner.catalog(token, "locations")
        return [(row["name"], hetzner.location_label(row["name"], row.get("city"))) for row in rows]
    if provider == "linode":
        return [(row["id"], row.get("label") or row["id"]) for row in await linode.regions()]
    rows = await vultr.catalog("/regions", "regions", token)
    return [(row["id"], f"{row.get('city') or row['id']} · {row.get('country', '')}".strip(" ·")) for row in rows]


async def plans(provider, token, region):
    if provider == "hetzner":
        rows = await hetzner.catalog(token, "server_types")
        return [(row, row.get("description") or row["name"]) for row in rows
                if hetzner.regional_price(row, region)]
    api = linode if provider == "linode" else vultr
    rows, images = await api.region_options(region)
    return [(dict(row, available_images=images), row.get("label") or row["id"]) for row in rows]


async def images(provider, token, plan):
    if provider == "hetzner":
        rows = await hetzner.catalog(token, "images", type="system",
                                     architecture=plan["architecture"], status="available")
        return [(row["name"], row.get("description") or row["name"]) for row in rows
                if row.get("name") and not row.get("deprecated")]
    if provider == "linode":
        return [(row["id"], row.get("label") or row["id"]) for row in plan["available_images"]
                if not str(row.get("vendor") or row.get("label", "")).lower().startswith("windows")]
    if provider == "vultr":
        return [(row["id"], row.get("name") or row["id"]) for row in plan["available_images"]]
    return [(key, name) for key, name in nocthost.images(plan["providerId"], plan["planId"], plan)
            if key not in nocthost.WINDOWS]


def form_for(provider, region, plan, image):
    if provider == "hetzner":
        return {"location": region, "server_type": plan["name"], "image": image}
    if provider == "linode":
        return {"region": region, "type": plan["id"], "image": image}
    if provider == "vultr":
        return {"region": region, "plan": plan["id"], "os_id": image}
    form = {"regionId": region, "planId": plan["planId"], "providerId": plan["providerId"], "osId": image}
    if plan["providerId"] == "nocthost":
        form["publicIpv4"] = bool(plan.get("withPublicIpv4") or plan.get("publicIpv4"))
    return form



def selected_monthly_cost(provider, plan, region, period="monthly"):
    if provider == "hetzner":
        quote = hetzner.regional_price(plan, region)
        return quote[0 if period == "hourly" else 1] if quote else None
    if provider == "linode":
        quote = linode.price(plan, region)
        return quote[period] if quote else None
    return vultr.price(plan, region, period)
