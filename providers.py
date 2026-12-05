"""Provision and inspect servers with the existing provider adapters."""

import asyncio
import json
import re
import secrets

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

import aws_ec2
import cherry
import cloud_saved
import doprax
import hetzner
import kamatera
import linode
import nocthost
import vultr

NAMES = {
    "hetzner": "Hetzner", "vultr": "Vultr", "linode": "Linode", "kamatera": "Kamatera",
    "cherry": "Cherry Servers", "aws": "Amazon AWS", "doprax": "Doprax", "nocthost": "NoctHost",
}
ERRORS = (aws_ec2.APIError, cherry.APIError, doprax.APIError, hetzner.APIError,
          kamatera.APIError, linode.APIError, nocthost.APIError, vultr.APIError)


def parse_credential(provider, text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    allowed_counts = {"aws": (2, 3), "kamatera": (2,)}.get(provider, (1,))
    if len(lines) not in allowed_counts or any(not re.fullmatch(r"[!-~]{8,4096}", line) for line in lines):
        raise ValueError("Invalid credential format")
    return json.dumps(lines) if provider in {"aws", "kamatera"} else lines[0]


async def credentials(provider, value):
    if provider == "aws":
        return json.loads(value)
    if provider == "kamatera":
        return await kamatera.authenticate(*json.loads(value))
    return value


async def check_credential(provider, value):
    token = await credentials(provider, value)
    if provider == "aws":
        await asyncio.to_thread(aws_ec2.call, token, "us-east-1", aws_ec2.regions)
    elif provider == "kamatera":
        await kamatera.list_servers(token)
    elif provider == "nocthost":
        await nocthost.request(token, "GET", "/servers", params={"limit": 1})
    elif provider == "doprax":
        await doprax.balance(token)
    else:
        api, path = {
            "hetzner": (hetzner.request, "/servers"), "vultr": (vultr.request, "/instances"),
            "linode": (linode.request, "/linode/instances"), "cherry": (cherry.request, "/teams"),
        }[provider]
        await api("GET", path, token)


def new_login(provider, offer):
    login = {"user": offer.get("user", "ubuntu" if provider == "aws" else "root")}
    if provider == "aws":
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        login["public"] = key.public_key().public_bytes(
            serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH,
        ).decode()
        login["key"] = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        ).decode()
    elif provider in {"linode", "kamatera", "nocthost"}:
        login["password"] = "Cd9a!" + secrets.token_urlsafe(24)
    return login


def aws_create(ec2, form, request_id, public_key):
    key_name = form["name"]
    ec2.import_key_pair(KeyName=key_name, PublicKeyMaterial=public_key.encode())
    try:
        return aws_ec2.create(ec2, {**form, "key": key_name}, request_id)
    finally:
        try:
            ec2.delete_key_pair(KeyName=key_name)
        except Exception:
            pass


async def provision(provider, offer, order_id, login, account_tag, credential):
    token = await credentials(provider, credential)
    form = dict(offer["form"])
    name = f"cd-{account_tag}-{order_id}"
    request_id = name
    if provider == "aws":
        form["name"] = name
        return await asyncio.to_thread(aws_ec2.call, token, offer["region_id"], aws_create, form, request_id, login["public"])
    if provider == "kamatera":
        return await kamatera.create_server(token, {**form, "name": name, "password": login["password"]})
    if provider == "hetzner":
        result = await hetzner.create(token, {**form, "name": name})
        login["password"] = result["root_password"]
        return str(result["server"]["id"])
    if provider == "linode":
        row = await linode.create(token, {**form, "label": name, "root_pass": login["password"]})
    elif provider == "vultr":
        row = await vultr.create(token, {**form, "label": name, "hostname": name})
    elif provider == "cherry":
        row = await cherry.create(token, offer["project_id"], {**form, "hostname": name})
        login["user"] = row.get("username") or login["user"]
    elif provider == "doprax":
        row = await doprax.create(token, {**form, "name": name}, request_id)
        return doprax.service_id(row["service_id"])
    else:
        row = (await nocthost.request(token, "POST", "/servers", body={
            **form, "label": name, "password": login["password"],
        }, request_id=request_id))["server"]
    if password := row.get("default_password") or row.get("password"):
        login["password"] = password
    return str(row["id"])


async def inspect(provider, offer, remote_id, login, credential):
    token = await credentials(provider, credential)
    server_id = remote_id
    if provider == "aws":
        row = await asyncio.to_thread(aws_ec2.call, token, offer["region_id"], aws_ec2.details, remote_id)
        if not row:
            return None
        address = cloud_saved.public_address([row.get("PublicIpAddress")])
        status = row["State"]["Name"]
    elif provider == "doprax":
        result = await doprax.details(token, remote_id)
        row = result["service"]
        access = result.get("access") or {}
        if not (access.get("password") or access.get("tempPass")) and row.get("status", "").lower() in {"active", "running", "ready"}:
            code = (row.get("metadata") or {}).get("vm_code")
            if code:
                access = {**access, **await doprax.access(token, code)}
        address = cloud_saved.public_address([access.get("public_ipv4"), access.get("public_ipv6")])
        status = row.get("status", "")
        if (access.get("password") or access.get("tempPass")):
            login["password"] = access.get("password") or access["tempPass"]
            login["user"] = access.get("username") or access.get("vmUsername") or login["user"]
    elif provider == "nocthost":
        row = (await nocthost.request(token, "GET", nocthost.item_path("servers", remote_id)))["server"]
        nat = row.get("nat") or {}
        address = cloud_saved.public_address([row.get("ipv4"), nat.get("ipv4"), row.get("ipv6")])
        if address == nat.get("ipv4"):
            login["port"] = nat.get("sshPort") or 22
        status = row["status"]
    else:
        if provider == "kamatera":
            command = await kamatera.command_status(token, remote_id)
            if command["status"] == "error":
                raise RuntimeError("Kamatera provisioning failed")
            if command["status"] != "complete":
                return None
            match = re.search(r"^Name:\s*([^\r\n]+)", str(command.get("log") or ""), re.M)
            name = match[1].strip() if match else command.get("server") or login["name"]
            servers = await kamatera.list_servers(token)
            matches = [server for server in servers if server.get("name") == name
                       and str(server.get("datacenter")).casefold() == offer["form"]["datacenter"].casefold()]
            if len(matches) != 1:
                return None
            server_id = matches[0]["id"]
            row = await kamatera.server_details(token, server_id)
            status = row.get("power") or matches[0].get("power", "")
        else:
            api, key = {"hetzner": (hetzner.server_details, int), "linode": (linode.details, int),
                        "vultr": (vultr.details, str), "cherry": (cherry.details, int)}[provider]
            row = await api(token, key(remote_id))
            status = row.get("power_status") or row.get("status") or row.get("state") or ""
            if provider == "vultr" and row.get("status") != "active":
                return None
        address = cloud_saved.instance_address(provider, row)
        if password := row.get("default_password") or row.get("password"):
            login["password"] = password
    status = str(status).lower()
    if status in {"error", "failed", "failed deployment", "destroyed", "terminated"}:
        raise RuntimeError("Provisioning failed")
    if status not in {"active", "running", "ready", "on", "online", "deployed", "delivered", "powered_on"} or not address:
        return None
    if not (login.get("key") or login.get("password")):
        return None
    return server_id, address


async def power(provider, offer, server_id, action, request_id, credential):
    token = await credentials(provider, credential)
    if provider == "aws":
        await asyncio.to_thread(aws_ec2.call, token, offer["region_id"], aws_ec2.change, server_id, action)
    elif provider == "nocthost":
        await nocthost.request(token, "POST", nocthost.item_path("servers", server_id) + "/" + action)
    elif provider == "doprax":
        await doprax.operation(token, server_id, action, request_id)
    else:
        api, key, actions = {
            "hetzner": (hetzner.change_server, int, ("poweron", "shutdown", "reboot")),
            "linode": (linode.set_power, int, ("boot", "shutdown", "reboot")),
            "vultr": (vultr.change_instance, str, ("start", "halt", "reboot")),
            "cherry": (cherry.change_server, int, ("power-on", "power-off", "reboot")),
            "kamatera": (kamatera.set_power, str, ("on", "off", "restart")),
        }[provider]
        await api(token, key(server_id), actions[("start", "stop", "reboot").index(action)])
