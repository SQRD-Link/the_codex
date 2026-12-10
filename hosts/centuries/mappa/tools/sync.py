#!/usr/bin/env python3
"""Build site/data/inventory.json from the live sources of truth.

    NetBox   -> hosts, IPs, roles, tags, parents        (required)
    Proxmox  -> lxc vs vm, running/stopped, node, guest IP if NetBox has none (optional)
    Omada    -> client counts per VLAN                   (optional)
    Omada    -> the live gateway ACL shown on the map     (optional, read-only)
    the_codex checkout -> services per host              (optional)
    Arcane   -> running compose projects per host        (optional, read-only key)
    Pangolin -> published resources: auth and targets    (optional, read-only org key)
    AdGuard  -> the DNS rewrites shown in the ledger     (optional, GET only; the login itself is admin)

It never edits the repo's policy.json. Anything NetBox disagrees with the policy
about goes into inventory["drift"] and shows on the map as Errata. It does not
get silently "fixed". Two things are read live instead of kept by hand: a guest
IP that NetBox lacks (from the Proxmox guest config) and the gateway ACL (from
Omada) and the DNS rewrites (from AdGuard), both published to the served copy of the policy with --publish-policy.

Standard library only, so it runs in a bare python:3.12-alpine container.

Environment (see .env.example):
    NETBOX_URL, NETBOX_TOKEN
    PROXMOX_URL, PROXMOX_TOKEN_ID, PROXMOX_TOKEN_SECRET, PROXMOX_VERIFY_TLS=1
    OMADA_URL, OMADA_ID, OMADA_CLIENT_ID, OMADA_CLIENT_SECRET, OMADA_SITE, OMADA_VERIFY_TLS=1
    ARCANE_URL, ARCANE_API_KEY, ARCANE_VERIFY_TLS=1
    PANGOLIN_URL, PANGOLIN_API_KEY, PANGOLIN_ORG (default sqrd)
    ADGUARD_URL, ADGUARD_USER, ADGUARD_PASSWORD, ADGUARD_VERIFY_TLS=1

Usage:
    python3 tools/sync.py [--policy site/data/policy.json] [--out site/data/inventory.json]
                          [--codex /path/to/the_codex] [--dry-run]
Exit codes: 0 written or unchanged, 1 NetBox unreachable, 2 bad policy.
"""
from __future__ import annotations

import argparse
import base64
from collections import Counter
import datetime as dt
import ipaddress
import json
import os
import pathlib
import re
import ssl
import sys
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent

# NetBox device-role slug -> map glyph
ROLE_KIND = {
    "hypervisor": "hypervisor",
    "nas": "nas",
    "gateway": "gateway",
    "router": "gateway",
    "switch": "switch",
    "access-point": "ap",
}


# ---------------------------------------------------------------- http helpers
def _ctx(verify: bool) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if not verify:  # homelab self-signed certs (Proxmox, Omada); opt-in via env only
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def http_json(url: str, headers: dict | None = None, data: dict | None = None, verify: bool = True, timeout: int = 20):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers={"Accept": "application/json", **(headers or {})})
    if body is not None:
        req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "mappa-sync/1.0")
    try:
        with urllib.request.urlopen(req, context=_ctx(verify), timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:  # surface the server's reason, not just the status
        with e:
            body = e.read(300).decode(errors="replace").replace("\n", " ")
        raise RuntimeError(f"{e.code} {e.reason} from {url.split('?')[0]}: {body}") from None


def env_bool(name: str, default: bool = True) -> bool:
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() not in ("0", "false", "no", "")


# ---------------------------------------------------------------- sources
class Norm:
    def __init__(self, aliases: dict[str, str]):
        self.aliases = {k.lower(): v for k, v in aliases.items()}

    def __call__(self, name: str) -> str:
        s = str(name).lower()
        for suffix in (".sqrd.link", ".local", ".lan"):
            if s.endswith(suffix):
                s = s[: -len(suffix)]
        return self.aliases.get(s, s)


def netbox_all(base: str, token: str, path: str) -> list[dict]:
    out, url = [], f"{base.rstrip('/')}/api/{path}?limit=500"
    # NetBox >= 4.5 v2 tokens ("nbt_<key>.<secret>") use Bearer; legacy v1 tokens use "Token"
    token = token.strip().strip('"\'')
    for prefix in ("Bearer ", "Token "):  # tolerate a scheme pasted into .env
        if token.startswith(prefix):
            token = token[len(prefix):].strip()
    scheme = "Bearer" if token.startswith("nbt_") else "Token"
    hdr = {"Authorization": f"{scheme} {token}"}
    while url:
        page = http_json(url, hdr)
        out += page.get("results", [])
        url = page.get("next")
    return out


def from_netbox(norm: Norm, drift: list, *, agents: dict[str, str] | None = None) -> tuple[list[dict], set[int]]:
    base, token = os.environ.get("NETBOX_URL"), os.environ.get("NETBOX_TOKEN")
    if not base or not token:
        raise RuntimeError("NETBOX_URL and NETBOX_TOKEN are required")
    devices = netbox_all(base, token, "dcim/devices/")
    vms = netbox_all(base, token, "virtualization/virtual-machines/")
    ips = netbox_all(base, token, "ipam/ip-addresses/")
    vlans = netbox_all(base, token, "ipam/vlans/")

    # every IP assigned to each object, so we can find legacy / secondary addresses
    by_obj: dict[tuple[str, int], list[str]] = {}
    for ip in ips:
        ao = ip.get("assigned_object") or {}
        owner = ao.get("device") or ao.get("virtual_machine")
        if not owner:
            continue
        kind = "device" if ao.get("device") else "vm"
        by_obj.setdefault((kind, owner["id"]), []).append(ip["address"].split("/")[0])

    hosts = []

    def mk(obj: dict, kind_key: str, kind: str) -> dict:
        name = norm(obj["name"])
        agent_id = (obj.get("custom_fields") or {}).get("arcane_environment_id")
        if agents is not None and agent_id is not None and agent_id != "":
            agents[name] = str(agent_id)
        primary = ((obj.get("primary_ip4") or {}).get("address") or "").split("/")[0] or None
        all_ips = by_obj.get((kind_key, obj["id"]), [])
        if not primary and all_ips:
            drift.append({"severity": "warn", "object": name, "message": f"No primary IPv4 in NetBox. Using {all_ips[0]}."})
            primary = all_ips[0]
        if not primary:
            drift.append({"severity": "warn", "object": name, "message": "No IP address in NetBox at all."})
        h = {
            "id": name,
            "ip": primary,
            "kind": kind,
            "role": obj.get("description") or ((obj.get("role") or {}).get("name")) or None,
            "status": (obj.get("status") or {}).get("value"),
            "tags": sorted(t["slug"] for t in obj.get("tags") or []),
            "netbox_id": obj["id"],
            "netbox_name": obj["name"],
        }
        legacy = [i for i in all_ips if i != primary]
        if legacy:
            h["legacy_ips"] = legacy
        return h

    for d in devices:
        role = ((d.get("role") or d.get("device_role") or {}).get("slug")) or ""
        h = mk(d, "device", ROLE_KIND.get(role, "device"))
        model = (d.get("device_type") or {}).get("model")
        if model and model.lower() != h["id"]:
            h["model"] = model
        hosts.append(h)
    for v in vms:
        h = mk(v, "vm", "vm")
        parent = (v.get("device") or {}).get("name")
        if parent:
            h["parent"] = norm(parent)
        hosts.append(h)

    for h in hosts:
        if h["netbox_name"].lower().replace(".sqrd.link", "") != h["id"]:
            drift.append({"severity": "info", "object": h["id"], "message": f"NetBox calls it {h['netbox_name']}, mapped through policy.aliases."})
        del h["netbox_name"]
    return hosts, {v["vid"] for v in vlans}


def _guest_ip(url: str, hdr: dict, verify: bool, r: dict) -> str | None:
    """First static IPv4 in a guest's Proxmox config: LXC `net<N>: ...,ip=A.B.C.D/NN`, VM (cloud-init) `ipconfig<N>: ip=A.B.C.D/NN,gw=...`.

    Declarative, so it is correct for a guest whose IP tag or NetBox record is missing. DHCP guests have no `ip=` address and return None.
    """
    kind = "lxc" if r["type"] == "lxc" else "qemu"
    cfg = http_json(f"{url.rstrip('/')}/api2/json/nodes/{r['node']}/{kind}/{r['vmid']}/config", hdr, verify=verify)["data"]
    key_re = re.compile(r"^(net|ipconfig)\d+$")
    for key in sorted(k for k in cfg if key_re.match(k)):
        m = re.search(r"(?:^|,)ip=(\d{1,3}(?:\.\d{1,3}){3})/", str(cfg[key]))
        if m:
            return m.group(1)
    return None


def from_proxmox(hosts: list[dict], norm: Norm, drift: list, expect_missing: set[str]) -> bool:
    url, tid, sec = (os.environ.get(k) for k in ("PROXMOX_URL", "PROXMOX_TOKEN_ID", "PROXMOX_TOKEN_SECRET"))
    if not (url and tid and sec):
        return False
    hdr, verify = {"Authorization": f"PVEAPIToken={tid}={sec}"}, env_bool("PROXMOX_VERIFY_TLS")
    res = http_json(f"{url.rstrip('/')}/api2/json/cluster/resources?type=vm", hdr, verify=verify)["data"]
    by = {norm(r["name"]): r for r in res if not r.get("template")}
    # Proxmox marks templates itself; they are images, not hosts, so they are never drawn or reported.
    templates = {norm(r["name"]) for r in res if r.get("template")}
    if templates:
        hosts[:] = [h for h in hosts if h["id"] not in templates]
        drift[:] = [d for d in drift if d["object"] not in templates]
    seen = set()
    for h in hosts:
        r = by.get(h["id"])
        if not r:
            if h["kind"] == "vm" and h["id"] not in expect_missing:
                drift.append({"severity": "info", "object": h["id"], "message": "VM in NetBox, not found in Proxmox."})
            continue
        seen.add(h["id"])
        h["kind"] = "lxc" if r["type"] == "lxc" else "vm"
        h["status"] = r.get("status", h.get("status"))
        h.setdefault("parent", norm(r["node"]))
        h["vmid"] = r.get("vmid")
        if not h.get("ip"):
            try:
                ip = _guest_ip(url, hdr, verify, r)
            except Exception as e:  # enrichment only
                ip = None
                drift.append({"severity": "info", "object": h["id"], "message": f"Could not read the Proxmox guest config: {e}"})
            if ip:
                h["ip"] = ip
                drift[:] = [d for d in drift if not (d["object"] == h["id"] and d["message"] == "No IP address in NetBox at all.")]
                drift.append({"severity": "info", "object": h["id"], "message": f"NetBox has no IP; using {ip} from the Proxmox guest config."})
    for name in sorted(set(by) - seen):
        drift.append({"severity": "warn", "object": name, "message": f"Guest {by[name]['vmid']} runs in Proxmox but is not in NetBox."})
    return True


def _omada_login() -> tuple | None:
    """(base, omadacId, siteId, auth header, verify) for the Omada Open API.

    None when OMADA_* isn't configured. Raises when Omada refuses or the site is missing.
    """
    url, oid, cid, sec = (os.environ.get(k) for k in ("OMADA_URL", "OMADA_ID", "OMADA_CLIENT_ID", "OMADA_CLIENT_SECRET"))
    if not (url and oid and cid and sec):
        return None
    verify, base = env_bool("OMADA_VERIFY_TLS"), url.rstrip("/")
    resp = http_json(
        f"{base}/openapi/authorize/token?grant_type=client_credentials",
        data={"omadacId": oid, "client_id": cid, "client_secret": sec},
        verify=verify,
    )
    if resp.get("errorCode") not in (0, None) or "result" not in resp:
        raise RuntimeError(f"token request refused: errorCode {resp.get('errorCode')}, {resp.get('msg')}")
    hdr = {"Authorization": f"AccessToken={resp['result']['accessToken']}"}
    sites = http_json(f"{base}/openapi/v1/{oid}/sites?page=1&pageSize=100", hdr, verify=verify)["result"]["data"]
    want = os.environ.get("OMADA_SITE")
    site = next((x for x in sites if not want or x["name"] == want), None)
    if not site:
        raise RuntimeError(f"site {want!r} not found")
    return base, oid, site["siteId"], hdr, verify


def from_omada(policy: dict, drift: list) -> dict[str, int] | None:
    try:
        sess = _omada_login()
        if sess is None:
            return None
        base, oid, sid, hdr, verify = sess
        clients = http_json(f"{base}/openapi/v1/{oid}/sites/{sid}/clients?page=1&pageSize=1000", hdr, verify=verify)["result"]["data"]
    except Exception as e:  # Omada is enrichment only; never fail the sync over it
        drift.append({"severity": "info", "object": "omada", "message": f"Client counts unavailable: {e}"})
        return None
    nets = [(v["id"], ipaddress.ip_network(v["subnet"])) for v in policy["vlans"]]
    counts: dict[str, int] = {}
    for c in clients:
        try:
            ip = ipaddress.ip_address(c.get("ip") or "")
        except ValueError:
            continue
        for vid, net in nets:
            if ip in net:
                counts[vid] = counts.get(vid, 0) + 1
    return counts


# The map draws one gear per distinct `rules` label, in a column that has room for nine
# (the legend starts below that). One gear per Omada rule overflowed it at 22 rules.
MAX_GEARS = 8  # leaves one row for the "default" gear


def _group_gears(live: list[dict]) -> None:
    """Give consecutive rules with the same action a shared `rules` label (e.g. "1-5"), so the map stays readable.

    First-match order is kept: rules are only grouped with their neighbours, never across a permit/deny change.
    The chunk size is the smallest that keeps the gear count within MAX_GEARS, so a short rule list stays one gear per rule.
    """
    runs: list[list[dict]] = []
    for r in live:
        if runs and runs[-1][0]["action"] == r["action"]:
            runs[-1].append(r)
        else:
            runs.append([r])
    k = 1
    while sum(-(-len(run) // k) for run in runs) > MAX_GEARS and k < len(live):
        k += 1
    for run in runs:
        for i in range(0, len(run), k):
            chunk = run[i:i + k]
            first, last = chunk[0]["rules"], chunk[-1]["rules"]
            label = first if first == last else f"{first}-{last}"
            for r in chunk:
                r["rules"] = label


def from_omada_acl(policy: dict, hosts: list[dict], drift: list) -> bool | None:
    """Read the live gateway ACL (Open API, GET only) and replace policy.acl.rules in memory with it.

    The caller publishes the result (see --publish-policy); the repo's policy.json is never edited.
    """
    try:
        sess = _omada_login()
        if sess is None:
            return None
        base, oid, sid, hdr, verify = sess
        root = f"{base}/openapi/v1/{oid}/sites/{sid}"

        def page(path: str) -> list[dict]:
            res = http_json(f"{root}{path}?page=1&pageSize=1000", hdr, verify=verify)["result"]
            return res["data"] if isinstance(res, dict) else res  # /profiles/groups/{type} returns a bare list

        nets = {n["id"]: n for n in page("/lan-networks")}
        groups = {g["groupId"]: g for t in (0, 1) for g in page(f"/profiles/groups/{t}")}
        acls = sorted(page("/acls/osg-acls"), key=lambda r: r["index"])
    except Exception as e:  # enrichment only; never fail the sync over it
        drift.append({"severity": "info", "object": "omada:acl", "message": f"Live ACL unavailable: {e}"})
        return None

    vlan_by_vid = {v["vid"]: v["id"] for v in policy["vlans"]}
    vlan_nets = [(v["id"], ipaddress.ip_network(v["subnet"])) for v in policy["vlans"]]
    host_by_ip = {}
    for h in hosts:
        for ip in [h.get("ip"), *h.get("legacy_ips", [])]:
            if ip:
                host_by_ip[ip] = h["id"]

    def ref_net(n: dict) -> str:
        return "vlan:" + vlan_by_vid.get(n.get("vlan"), f"vid{n.get('vlan')}")

    def refs_group(g: dict) -> list[str]:
        out = []
        for e in g.get("ipList", []):
            ip, mask = e["ip"], e.get("mask", 32)
            if mask == 32:
                out.append("host:" + host_by_ip[ip] if ip in host_by_ip else f"ip:{ip}")
            else:
                net = ipaddress.ip_network(f"{ip}/{mask}", strict=False)
                out.append("vlan:" + next((vid for vid, n in vlan_nets if n == net), f"net:{net}"))
        return out

    def resolve(kind: int, ids: list[str]) -> tuple[list[str], set | None]:
        refs: list[str] = []
        ports: set | None = None
        for i in ids:
            if kind == 0 and i in nets:
                refs.append(ref_net(nets[i]))
            elif i in groups:
                refs += refs_group(groups[i])
                if groups[i].get("portList"):
                    ports = (ports or set()) | {str(x) for x in groups[i]["portList"]}
            else:
                refs.append(f"unknown:{i}")
        return refs, ports

    live: list[dict] = []
    skipped, undrawn = 0, []
    for r in acls:
        d = r.get("direction") or {}
        if not r.get("status"):
            continue
        if not d.get("lanToLan") or d.get("lanToWan") or d.get("wanInIds") or d.get("vpnInIds"):
            skipped += 1  # the map only models LAN-to-LAN
            continue
        src, _ = resolve(r["sourceType"], r["sourceIds"])
        dst, ports = resolve(r["destinationType"], r["destinationIds"])
        src, dst = list(dict.fromkeys(src)), list(dict.fromkeys(dst))  # two groups can list the same host
        bad = [t for t in src + dst if not t.startswith(("vlan:", "host:"))]
        if bad or (ports and not all(str(x).isdigit() for x in ports)):
            undrawn.append(f"rule {r['index']} ({r.get('description') or 'unnamed'}): " + (", ".join(bad) if bad else "port ranges"))
            continue
        row = {
            "id": f"omada-{r['index']}",
            "rules": str(r["index"]),
            "action": "permit" if r["policy"] else "deny",
            "from": src,
            "to": dst,
            "verified": True,
        }
        if ports:
            row["ports"] = sorted(int(x) for x in ports)
        if r.get("description"):
            row["note"] = r["description"]
        live.append(row)
    if skipped:
        drift.append({"severity": "info", "object": "omada:acl", "message": f"{skipped} gateway ACL rule(s) are not LAN-to-LAN and are not drawn."})
    for line in undrawn:
        drift.append({"severity": "warn", "object": "omada:acl", "message": f"Not drawn, refers to something that is not a known host or VLAN: {line}."})
    _group_gears(live)
    # The map shows the live rules. policy.json keeps its own copy only as a fallback for when Omada is unreachable.
    acl = policy.setdefault("acl", {})
    acl["rules"] = live
    acl["source"] = "Live from the Omada Open API (read-only), rebuilt by mappa-sync on every run."
    acl["default"] = acl.get("default", "unknown")
    return True


def from_adguard(policy: dict, hosts: list[dict], drift: list) -> bool | None:
    """Read the DNS rewrites from AdGuard Home (GET /control/rewrite/list) and make them the DNS ledger.

    Replaces policy["dns"] in memory with the live rewrites, in AdGuard's order. A rewrite keeps the note of a
    hand-written entry for the same record as long as it still points at the same place. Entries marked
    `"manual": true` (records AdGuard does not hold, e.g. Cloudflare's) are appended unchanged.
    AdGuard has one role (admin), so the login can write even though this only ever GETs.
    """
    url, user, pw = (os.environ.get(k) for k in ("ADGUARD_URL", "ADGUARD_USER", "ADGUARD_PASSWORD"))
    if not (url and user and pw):
        return None
    try:
        auth = base64.b64encode(f"{user}:{pw}".encode()).decode()
        rewrites = http_json(f"{url.rstrip('/')}/control/rewrite/list", {"Authorization": f"Basic {auth}"}, verify=env_bool("ADGUARD_VERIFY_TLS"))
    except Exception as e:  # enrichment only; the hand-kept ledger stays as the fallback
        drift.append({"severity": "info", "object": "adguard", "message": f"DNS rewrites unavailable: {e}"})
        return None
    host_by_ip = {ip: h["id"] for h in hosts for ip in [h.get("ip"), *h.get("legacy_ips", [])] if ip}
    static = {d["record"]: d for d in policy.get("dns", [])}
    has_internet = "internet" in (policy.get("edge") or {})
    ledger: list[dict] = []
    for rw in rewrites:
        rec, ans = rw.get("domain"), rw.get("answer", "")
        if not rec or rw.get("enabled") is False:
            continue
        try:
            ip = ipaddress.ip_address(ans)
        except ValueError:
            ip = None  # a hostname (CNAME-style rewrite), so outside the lab
        if ip is not None and ans in host_by_ip:
            target = "host:" + host_by_ip[ans]
        elif (ip is None or not ip.is_private) and has_internet:
            target = "edge:internet"
        else:
            drift.append({"severity": "warn", "object": "adguard", "message": f"Rewrite {rec} -> {ans} points at an address that is not a known host. Not drawn."})
            continue
        entry = {"record": rec, "target": target, "value": ans}
        old = static.get(rec)
        if old and old.get("target") == target and old.get("note"):
            entry["note"] = old["note"]
        ledger.append(entry)
    ledger += [d for d in policy.get("dns", []) if d.get("manual")]
    policy["dns"] = ledger
    return True


def from_codex(hosts: list[dict], codex: pathlib.Path | None) -> bool:
    """hosts/<host>/<app>/docker-compose.yml in the_codex -> services on that host."""
    if not codex or not (codex / "hosts").is_dir():
        return False
    by = {h["id"]: h for h in hosts}
    for hdir in (codex / "hosts").iterdir():
        h = by.get(hdir.name)
        if not h or not hdir.is_dir():
            continue
        apps = sorted(p.parent.name for p in hdir.glob("*/docker-compose.y*ml"))
        if apps:
            h["services"] = apps
    return True


def _arcane_pages(base: str, path: str, hdr: dict, verify: bool) -> list[dict]:
    """Read a complete Arcane v3 container list or reject the snapshot."""
    out: list[dict] = []
    seen: set[str] = set()
    expected: int | None = None
    while True:
        page = http_json(f"{base}{path}?start={len(out)}&limit=100", hdr, verify=verify)
        if not isinstance(page, dict) or page.get("success") is not True or not isinstance(page.get("data"), list):
            raise ValueError("unexpected Arcane container response")
        pagination = page.get("pagination") or {}
        total, more = pagination.get("totalItems"), pagination.get("hasNextPage")
        if type(total) is not int or total < 0 or type(more) is not bool or (expected is not None and total != expected):
            raise ValueError("Arcane container page total missing or changed while reading")
        expected = total
        rows = page["data"]
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"] or row["id"] in seen:
                raise ValueError("Arcane container page has a missing or duplicate ID")
            if not isinstance(row.get("state"), str):
                raise ValueError("Arcane container page has a missing state")
            seen.add(row["id"])
        out.extend(rows)
        if (more and (not rows or len(out) >= total)) or (not more and len(out) != total):
            raise ValueError("Arcane container pagination was incomplete")
        if not more:
            return out


def from_arcane(hosts: list[dict], norm: Norm, drift: list, codex_listed: bool = False,
                vlans: list[dict] | None = None, *, agents: dict[str, str]) -> bool:
    """Running Docker Compose projects per host. IDs come from NetBox's arcane_environment_id field.
    The key only needs containers:list for the mapped agents; agent discovery is not required.

    A running container with its own address inside a policy VLAN (a macvlan, e.g. the secondary AdGuard) is not a
    NetBox device or VM, but ACL rules name it. It becomes a host of kind "container" on the agent's host,
    named after the container (rename it through policy.aliases)."""
    url, key = os.environ.get("ARCANE_URL"), os.environ.get("ARCANE_API_KEY")
    if not (url and key):
        return False
    if not agents:
        drift.append({"severity": "warn", "object": "arcane", "message": "No NetBox hosts have an Arcane agent ID."})
        return False
    base, hdr, verify = url.rstrip("/") + "/api", {"X-Api-Key": key.strip()}, env_bool("ARCANE_VERIFY_TLS")
    by = {h["id"]: h for h in hosts}
    known_ips = {ip for h in hosts for ip in [h.get("ip"), *h.get("legacy_ips", [])] if ip}
    lan = [ipaddress.ip_network(v["subnet"]) for v in (vlans or [])]
    covered: set[str] = set()
    id_counts = Counter(agents.values())
    for host_id, agent_id in agents.items():
        if host_id not in by or id_counts[agent_id] != 1 or not re.fullmatch(r"0|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", agent_id):
            drift.append({"severity": "warn", "object": host_id, "message": "Invalid or duplicate Arcane agent mapping in NetBox."})
            continue
        h = by[host_id]
        try:
            rows = _arcane_pages(base, f"/agents/{agent_id}/containers", hdr, verify)
        except Exception as e:  # one unreachable agent must not hide the rest
            drift.append({"severity": "warn", "object": host_id, "message": f"Arcane inventory unavailable; kept fallback services: {e}"})
            continue
        running: set[str] = set()
        for c in rows:
            if c.get("state") != "running":
                continue
            labels = c.get("labels") or {}
            cname = (c.get("names") or ["?"])[0].lstrip("/")
            name = labels.get("com.docker.compose.project") or cname
            running.add(name.removeprefix("ix-"))  # TrueNAS prefixes its apps with ix-
            for net in ((c.get("networkSettings") or {}).get("networks") or {}).values():
                ip = net.get("ipAddress")
                if not ip or ip in known_ips or not any(ipaddress.ip_address(ip) in n for n in lan):
                    continue
                cid = norm(cname)
                if cid in by:
                    drift.append({"severity": "info", "object": cid, "message": f"Container {cname} has LAN address {ip}, but a host with that name already exists."})
                    continue
                new = {"id": cid, "ip": ip, "kind": "container", "role": (c.get("image") or "").split(":")[0] or None,
                       "parent": host_id, "status": "running", "tags": []}
                hosts.append(new)
                by[cid] = new
                known_ips.add(ip)
        # only compare against the_codex when from_codex really filled services (otherwise they are seed text)
        for app in sorted(set(h.get("services", [])) - running) if codex_listed else []:
            if app.lower() in {r.lower() for r in running}:
                continue
            drift.append({"severity": "info", "object": host_id, "message": f"{app} is in the_codex but not running according to Arcane."})
        h["services"] = sorted(running)
        covered.add(host_id)
    return bool(covered)


def _is_ip(x: str) -> bool:
    try:
        ipaddress.ip_address(x)
        return True
    except ValueError:  # a hostname target
        return False


def from_pangolin(policy: dict, hosts: list[dict], drift: list) -> bool:
    """Published resources (GET only): flag resources with no auth that policy.expect.no_pangolin_auth doesn't
    allow, targets on a host's legacy IP, targets on an address no host owns, and enabled resources whose
    targets are all disabled. The resource list already carries each resource's targets."""
    url, key = os.environ.get("PANGOLIN_URL"), os.environ.get("PANGOLIN_API_KEY")
    if not (url and key):
        return False
    org = os.environ.get("PANGOLIN_ORG", "sqrd")
    hdr = {"Authorization": f"Bearer {key.strip()}"}
    resources: list[dict] = []
    page = 1
    while True:
        res = http_json(f"{url.rstrip('/')}/org/{org}/resources?page={page}&pageSize=100", hdr)["data"]
        resources += res["resources"]
        if not res["resources"] or len(resources) >= res["pagination"]["total"]:
            break
        page += 1

    current, legacy = {}, {}
    for h in hosts:
        if h.get("ip"):
            current[h["ip"]] = h["id"]
        for ip in h.get("legacy_ips", []):
            legacy[ip] = h["id"]
    for d in policy.get("dns_servers", []):  # e.g. the secondary AdGuard has its own IP
        current.setdefault(d["ip"], d["host"])
    allowed = set(policy.get("expect", {}).get("no_pangolin_auth", []))

    for r in resources:
        name = r.get("name") or r.get("fullDomain") or str(r["resourceId"])
        if r.get("enabled") and not any(r.get(k) for k in ("sso", "passwordId", "pincodeId", "whitelist", "headerAuthId")) and name not in allowed:
            drift.append({"severity": "warn", "object": name, "message": "Published through Pangolin without any auth, and policy.expect.no_pangolin_auth doesn't list it."})
        targets = r.get("targets") or []
        if r.get("enabled") and targets and not any(t.get("enabled") for t in targets):
            drift.append({"severity": "warn", "object": name, "message": "Pangolin resource is enabled but all its targets are disabled."})
        for t in targets:
            ip = t.get("ip")
            if ip in legacy:
                drift.append({"severity": "warn", "object": name, "message": f"Pangolin target {ip}:{t.get('port')} is {legacy[ip]}'s legacy address."})
            elif ip and ip not in current and _is_ip(ip):
                drift.append({"severity": "info", "object": name, "message": f"Pangolin target {ip}:{t.get('port')} is not a known host address."})
    return True


# ---------------------------------------------------------------- checks
def check_policy(policy: dict, hosts: list[dict], nb_vids: set[int] | None, drift: list, norm: Norm) -> None:
    nets = [(v["id"], ipaddress.ip_network(v["subnet"])) for v in policy["vlans"]]
    gw = norm(policy.get("gateway", {}).get("id", ""))
    for h in hosts:
        if h["id"] == gw or not h.get("ip"):
            continue
        ip = ipaddress.ip_address(h["ip"])
        if not any(ip in n for _, n in nets):
            drift.append({"severity": "warn", "object": h["id"], "message": f"{h['ip']} is in no VLAN the policy knows. It won't be drawn."})
    if nb_vids is not None:
        missing = [f"{v['name']} ({v['vid']})" for v in policy["vlans"] if v["vid"] not in nb_vids]
        if missing:
            drift.append({"severity": "warn", "object": "netbox:vlans", "message": "Missing from NetBox: " + ", ".join(missing) + "."})
    by_id = {h["id"]: h for h in hosts}
    for hid, want in policy.get("expect", {}).get("vlan", {}).items():
        h = by_id.get(norm(hid))
        if not h or not h.get("ip"):
            continue
        got = next((vid for vid, n in nets if ipaddress.ip_address(h["ip"]) in n), None)
        if got != want:
            drift.append({"severity": "warn", "object": h["id"], "message": f"NetBox primary IP {h['ip']} puts it in {got or 'no VLAN'}, policy expects {want}."})
    allowed = set(policy.get("expect", {}).get("no_ansible", []))
    for h in hosts:
        if "no_ansible" in h.get("tags", []) and h["id"] not in allowed:
            drift.append({"severity": "warn", "object": h["id"], "message": "Tagged no_ansible in NetBox, but policy.expect.no_ansible doesn't list it. Bulk playbooks will skip it."})
    ids = {h["id"] for h in hosts}
    refs = []
    for r in policy.get("acl", {}).get("rules", []):
        refs += [t[5:] for t in r["from"] + r["to"] if t.startswith("host:")]
    refs += [d["target"][5:] for d in policy.get("dns", []) if d.get("target", "").startswith("host:")]
    refs += list(policy.get("host_overrides", {}))
    for ref in sorted(set(norm(x) for x in refs) - ids - {gw}):
        drift.append({"severity": "warn", "object": ref, "message": "Named in policy.json, but no such host in the inventory."})


# ---------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--policy", default=str(ROOT / "site/data/policy.json"))
    ap.add_argument("--out", default=str(ROOT / "site/data/inventory.json"))
    ap.add_argument("--codex", default=os.environ.get("CODEX_PATH"))
    ap.add_argument("--publish-policy", help="write the effective policy (live ACL rules applied) here; point it at the served copy, never at the repo file")
    ap.add_argument("--dry-run", action="store_true", help="print, don't write")
    a = ap.parse_args()

    try:
        policy = json.loads(pathlib.Path(a.policy).read_text())
    except Exception as e:
        print(f"policy unreadable: {e}", file=sys.stderr)
        return 2
    norm = Norm(policy.get("aliases", {}))
    drift: list[dict] = []
    sources = {"netbox": False, "proxmox": False, "omada": False, "omada_acl": False, "codex": False, "arcane": False, "pangolin": False, "adguard": False}

    agents: dict[str, str] = {}
    try:
        hosts, nb_vids = from_netbox(norm, drift, agents=agents)
        sources["netbox"] = True
    except Exception as e:
        print(f"NetBox failed, keeping the old inventory: {e}", file=sys.stderr)
        return 1

    expect = policy.get("expect", {})
    try:
        sources["proxmox"] = from_proxmox(hosts, norm, drift, set(expect.get("not_in_proxmox", [])))
    except Exception as e:
        drift.append({"severity": "info", "object": "proxmox", "message": f"Unavailable: {e}"})
    counts = from_omada(policy, drift)
    sources["omada"] = counts is not None
    sources["codex"] = from_codex(hosts, pathlib.Path(a.codex) if a.codex else None)
    try:
        sources["arcane"] = from_arcane(hosts, norm, drift, sources["codex"], policy.get("vlans"), agents=agents)
    except Exception as e:
        drift.append({"severity": "info", "object": "arcane", "message": f"Unavailable: {e}"})
    sources["omada_acl"] = bool(from_omada_acl(policy, hosts, drift))
    try:
        sources["pangolin"] = from_pangolin(policy, hosts, drift)
    except Exception as e:
        drift.append({"severity": "info", "object": "pangolin", "message": f"Unavailable: {e}"})
    try:
        sources["adguard"] = bool(from_adguard(policy, hosts, drift))
    except Exception as e:
        drift.append({"severity": "info", "object": "adguard", "message": f"Unavailable: {e}"})
    check_policy(policy, hosts, nb_vids, drift, norm)

    clients = [
        {"id": f"{v['id']}-devices", "vlan": v["id"], "label": v["clients"], "count": (counts or {}).get(v["id"])}
        for v in policy["vlans"]
        if v.get("clients")
    ]
    hosts.sort(key=lambda h: h["id"])
    inv = {
        "$schema": "../../schema/inventory.schema.json",
        "generated_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "generator": "tools/sync.py (" + ", ".join(k for k, v in sources.items() if v) + ")",
        "sources": sources,
        "hosts": hosts,
        "clients": clients,
        "drift": drift,
    }

    out = pathlib.Path(a.out)
    text = json.dumps(inv, indent=2, ensure_ascii=False) + "\n"
    if a.dry_run:
        print(text)
        return 0
    if a.publish_policy and (sources["omada_acl"] or sources["adguard"]):
        pub = pathlib.Path(a.publish_policy)
        ptmp = pub.with_suffix(".tmp")
        ptmp.write_text(json.dumps(policy, indent=2, ensure_ascii=False) + "\n")
        ptmp.replace(pub)
    # only rewrite when something other than the timestamp changed, so git history stays meaningful
    if out.exists():
        try:
            old = json.loads(out.read_text())
            if {k: v for k, v in old.items() if k != "generated_at"} == {k: v for k, v in inv.items() if k != "generated_at"}:
                print("inventory unchanged")
                return 0
        except json.JSONDecodeError:
            pass
    tmp = out.with_suffix(".tmp")
    tmp.write_text(text)
    tmp.replace(out)
    print(f"wrote {out}: {len(hosts)} hosts, {len(drift)} drift notes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
