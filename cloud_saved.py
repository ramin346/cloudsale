"""Public addresses returned by supported provider APIs."""

from ipaddress import ip_address


def public_address(values):
    found = []
    for value in values:
        if not isinstance(value, str):
            continue
        try:
            address = ip_address(value.removesuffix("/128"))
        except ValueError:
            continue
        if address.is_global and not address.is_multicast:
            found.append(address)
    return str(min(found, key=lambda address: address.version)) if found else None


def instance_address(provider, instance):
    if provider == "linode":
        return public_address([*(instance.get("ipv4") or []), instance.get("ipv6")])
    if provider == "hetzner":
        public = instance.get("public_net") or {}
        return public_address([(public.get(version) or {}).get("ip") for version in ("ipv4", "ipv6")])
    if provider == "vultr":
        return public_address([instance.get("main_ip"), instance.get("v6_main_ip")])
    if provider == "cherry":
        addresses = instance.get("ip_addresses") or []
        primary = [entry.get("address") for entry in addresses if isinstance(entry, dict) and entry.get("type") == "primary-ip"]
        return public_address(primary) or public_address([entry.get("address") for entry in addresses if isinstance(entry, dict)])
    return public_address([
        ip for network in instance.get("networks") or [] if isinstance(network, dict)
        for ip in network.get("ips") or []
    ])
