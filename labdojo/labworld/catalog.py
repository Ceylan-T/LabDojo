"""Public, deterministic inventory views. Policy decisions consume the same rows as the terminal."""
from __future__ import annotations

import base64
from hashlib import sha256
import hmac
import json
import shlex

from labdojo.cli.receipt import DEFAULT_LIMIT, canonical_json, format_receipt

from . import CONNECTED_LAYOUT_ID, transport

MAX_LIMIT = 100
PATH_HELP = "lab path --carrier ID --to PORT"
STATION_HELP = "lab stations [--action NAME] [--available] [--zone ID] [--limit N] [--cursor TOKEN]"
_DEFAULTS = {"kind": "devices", "limit": DEFAULT_LIMIT, "action": None, "carrier": None,
             "zone": None, "cursor": None, "available": False, "summary": False, "command": "list"}
_KINDS = {"devices", "ports", "routes", "carriers", "plates"}


def _path_help(version):
    if version is not None and version >= transport.CARRIER_VERSION:
        return "lab path --carrier CARRIER|RACK.SLOT --to DEVICE|PORT|home"
    return "lab path --carrier ID --to DEVICE|PORT" if version is not None and version >= transport.NAMED_VERSION else PATH_HELP


def _station_help(version):
    if version is not None and version >= transport.CARRIER_VERSION:
        return STATION_HELP.replace("lab stations", "lab stations [--carrier ID|RACK.SLOT]")
    return STATION_HELP


def catalog_help(layout, version=None):
    lab = "lab routes [--carrier ID] [--available]"
    if layout == CONNECTED_LAYOUT_ID:
        lab += " | " + _station_help(version) + " | " + _path_help(version)
    return {
        "list": ("list [--kind devices|plates|carriers|ports|routes] [--action NAME] [--zone ID] "
                 "[--available] [--carrier ID] [--limit 1..100] [--cursor TOKEN]"),
        "instrument": "instrument list [--action NAME] | instrument describe DEVICE [ACTION|--available]",
        "lab": lab,
    }


class CatalogQueryError(ValueError):
    def __init__(self, message, parameter="cursor", error_id="InvalidCursor"):
        super().__init__(message)
        self.error_id, self.parameter = error_id, parameter
        self.fix = "repeat the query without --cursor" if parameter == "cursor" else "check help for list options"


def _params(supplied, *, multi=False):
    if type(supplied) is not dict or supplied.keys() - _DEFAULTS.keys():
        raise ValueError("Unexpected catalog parameters")
    p = {**_DEFAULTS, **supplied}
    for name in ("kind", "action", "carrier", "zone", "cursor", "command"):
        value = p[name]
        if value is not None and (type(value) is not str or not value.strip() or not value.isprintable()
                                  or len(value) > 1024 or value.startswith("--")):
            raise CatalogQueryError(f"Invalid {name}", name, "InvalidFilter")
    if p["command"] not in ("list", "instrument list", "lab routes", "lab stations"):
        raise ValueError("Unknown catalog query")
    if p["kind"] == "slots":
        p["kind"] = "ports"
    station = p["command"] == "lab stations" and p["kind"] == "stations"
    if (not station and p["kind"] not in _KINDS) or type(p["summary"]) is not bool or type(p["available"]) is not bool:
        raise ValueError("Expected devices, plates, carriers, ports or routes and boolean switches")
    if p["action"] and p["kind"] not in ("devices", "routes", "stations"):
        raise ValueError("Action filters require devices or routes")
    if p["carrier"] and (p["kind"] == "devices" or (station and not multi)):
        raise ValueError("Use lab routes --carrier ID to find a route")
    if type(p["limit"]) is not int or not 1 <= p["limit"] <= MAX_LIMIT:
        raise ValueError(f"Limit must be from 1 to {MAX_LIMIT}")
    return p


def _path_params(options, version=None):
    if set(options) != {"carrier", "to"} or any(
        type(v) is not str or not 1 <= len(v) <= 1024 or not v.isprintable()
        or v.startswith("-") or any(c.isspace() for c in v) for v in options.values()
    ):
        raise CatalogQueryError("Expected " + _path_help(version), "arguments", "InvalidFilter")
    return {"command": "lab path", **options}


def parse_query(tokens, *, layout=None, version=None):
    """Return the normalized list request, or None for a different command."""
    if not isinstance(tokens, (tuple,list)) or any(type(t) is not str for t in tokens):
        raise ValueError("Expected a list of command tokens")
    if not tokens:
        return None
    if layout == CONNECTED_LAYOUT_ID and list(tokens[:2]) == ["lab", "path"]:
        command, options, rest = "lab path", {}, tokens[2:]
    elif layout == CONNECTED_LAYOUT_ID and list(tokens[:2]) == ["lab", "stations"]:
        command, options, rest = "lab stations", {"kind": "stations"}, tokens[2:]
    elif tokens[0] == "list":
        command, options, rest = "list", {}, tokens[1:]
    elif list(tokens[:2]) in (["instrument", "list"], ["lab", "routes"]):
        command, rest = " ".join(tokens[:2]), tokens[2:]
        options = {"kind": "devices" if command == "instrument list" else "routes"}
    else:
        return None
    words = iter(rest)
    for word in words:
        flag, sep, value = word.partition("=")
        name = flag[2:]
        allowed = ("carrier", "to") if command == "lab path" else _DEFAULTS
        if not flag.startswith("--") or name not in allowed or name in options or name in ("summary", "command"):
            if command == "lab path":
                raise ValueError("Unknown or repeated option. Use " + _path_help(version))
            raise ValueError(f"Unknown or repeated list option {flag}")
        if name == "available":
            if sep:
                raise ValueError("--available does not take a value")
            options[name] = True
            continue
        raw = value if sep else next(words, None)
        if not raw or raw.startswith("--"):
            raise ValueError(f"Expected a value for {flag}")
        if name == "limit":
            if not raw.isascii() or not raw.isdecimal() or len(raw) > 3:
                raise ValueError("Expected a positive integer limit")
            raw = int(raw)
        options[name] = raw
    if command == "lab path":
        return _path_params(options, version)
    return _params({"command": command, "summary": command == "list" and "kind" not in options, **options},
                   multi=transport.carriers_enabled(layout, version))


def _inventory(s):
    # Project known public fields only. Neither the rows nor the cursor depend on hidden configuration.
    from labdojo.cli.unified_metered import MOVE_ACTIONS, iter_routes
    zones = {name: z for z, names in s.get("zones", {}).items() for name in names}
    devices, ports, carriers, routes = {}, {}, {}, {}
    multi = transport.carriers_enabled(s.get("layout_id"), s.get("task_version"))
    docked = transport.docking_enabled(s.get("layout_id"), s.get("task_version"))
    if multi:
        from . import carrier_rules
        from .carrier_setup import DEEP_DEVICE, DEEP_FORMAT, entries, stop_kind
        stop = stop_kind(s["task_version"])
        hardware = {key: dev["handling"] for key, dev in s["devices"].items()
                    if dev.get("handling") and carrier_rules.matched_fixture(key, s["devices"], version=s["task_version"])}
        dedicated = {DEEP_DEVICE: {"formats": [DEEP_FORMAT], "entries": entries(DEEP_DEVICE),
                                   stop: f"{stop}.{DEEP_DEVICE}"}}
    for name, dev in sorted(s.get("devices", {}).items()):
        view = dev.get("public_state", {})
        state = dev.get("state", view.get("state"))
        zone = dev.get("zone") or view.get("zone") or zones.get(name)
        row = {"asset": dev.get("asset"), "state": state, "actions": sorted(dev.get("call_actions", ())),
               "available": state == "idle" and not s.get("sealed") and not dev.get("active_job")}
        if zone:
            row["zone"] = zone
        if dev.get("family"):
            row["family"] = dev["family"]
        if row["asset"] == "absorbance_reader":
            for field in ("seconds_per_read", "active_deadline_s", "tray_open", "wavelengths_nm"):
                if field in view:
                    row[field] = view[field]
        devices[name] = row
    accessible = set()
    for name, port in sorted(s.get("slots", {}).items()):
        owner = port["owner"]
        zone = port.get("zone") or zones.get(name) or devices.get(owner, {}).get("zone")
        if (not s.get("sealed") and port.get("confirmed") and not port.get("blocked")
                and (owner not in devices or devices[owner]["available"])
                and (not port.get("require_access_open") or port.get("access_open") is True)):
            accessible.add(name)
        ports[name] = {"id": name, "owner": owner, "occupant": port.get("occupant"),
                       "accepts": list(port.get("accepts", ())), "zone": zone,
                       "available": name in accessible and bool(port.get("available")) and not port.get("occupant")}
    for name, carrier in sorted(s.get("carriers", {}).items()):
        port = carrier.get("port_id")
        carriers[name] = {"id": name, "format": carrier["format"], "port": port,
                          "sealed": carrier.get("sealed"), "zone": ports.get(port, {}).get("zone"),
                          "confirmed": carrier.get("confirmed"), "state": carrier.get("state"),
                          "available": port in accessible and bool(carrier.get("confirmed"))}
        if multi and "kind" in carrier:
            row = carriers[name]
            row.update({key: carrier[key] for key in ("kind", "home", "rack", "staging", "members") if key in carrier})
            if row["kind"] == "rack":
                row["packed"] = carrier_rules.packed(s, name)
                row["accessible"] = row["available"]
                row["available"] = row["accessible"] and row["packed"]
            elif row["kind"] == "insert":
                row["rack_port"] = s["carriers"][row["rack"]]["port_id"]
    for name, device in s.get("devices", {}).items():
        plan = device.get("transport", {})
        for action, src, dst in iter_routes(plan):
            key = f"{name}:{action}:{src}->{dst}"
            if src not in ports or dst not in ports:
                continue
            origin, dest = ports[src], ports[dst]
            carried = carriers.get(origin["occupant"])
            # An empty source has nothing to move or transfer. A transfer also
            # needs an accessible, unsealed receiving plate, unlike a move.
            receiving = carriers.get(dest["occupant"])
            ready = bool(devices[name]["available"] and carried and carried["available"]
                         and carried["port"] == src and dst in accessible)
            if ready and action in MOVE_ACTIONS:
                ready = dest["available"] and (not dest["accepts"] or carried["format"] in dest["accepts"])
                if multi and ready:
                    ready = carrier_rules.refusal(s, carried["id"], name, action, src, dst) is None
            elif ready:
                ready = bool(receiving and receiving["available"] and receiving["port"] == dst
                             and not carried["sealed"] and not receiving["sealed"])
            routes[key] = {"id": key, "device": name, "action": action, "from": src, "to": dst,
                           "from_zone": origin["zone"], "to_zone": dest["zone"], "zone": devices[name].get("zone"),
                           "available": ready, "duration_s": plan.get("duration_s"),
                           "costs": {k: v for k, v in plan.get("costs", {}).items() if k in ("moves", "tips", "actions")}}
            if docked and action in transport.DEEP_ACTIONS | {"load_plate", "unload_plate"}:
                arm = device.get("station_arm")
                routes[key]["arm_ready"] = bool(devices.get(arm, {}).get("available"))
    plates = {k: v for k, v in carriers.items()
              if v["format"].startswith("microplate_") or v.get("kind") == "dedicated_plate"}
    return {"devices": devices, "ports": ports, "carriers": carriers, "plates": plates, "routes": routes,
            **({"handling": hardware, "dedicated": dedicated} if multi else {}),
            **({"docked": True} if docked else {})}


def _stations(inventory, *, version=3):
    """Index the public handoff on each arm separately from any installed device seats."""
    from .connected import R1_EXCHANGES, handoff, installed, ring_order, station_arm, station_entries

    config = installed()
    devices, ports = inventory["devices"], inventory["ports"]
    order = ring_order(config)
    docked = version >= transport.DOCK_VERSION
    through = "lane." if docked else "dock."
    for index, name in enumerate(order):
        if name == "manual":
            continue
        arm = station_arm(config, name, devices=devices)
        device = devices[name]
        stop, dock = handoff(name, version), "dock." + name
        targets = list(station_entries(config, name, version=version))
        exchange = {}
        if version >= transport.R1_VERSION and name in R1_EXCHANGES:
            exchange = {"handoff": R1_EXCHANGES[name][0], "via": stop,
                        "load": "load_plate", "unload": "unload_plate"}
        if name in inventory.get("handling", {}):
            fixture = inventory["handling"][name]
            exchange = {"handoff": "rack_exchange", "via": fixture["interface"],
                        "load": "load_item", "unload": "unload_item",
                        "gripper": fixture["gripper"], "formats": fixture["formats"],
                        "rack_formats": fixture["rack_formats"], "item_entries": fixture["entries"]}
        elif name in inventory.get("dedicated", {}):
            exchange = {"handoff": "dedicated_plate", "via": stop, "load": "load_special",
                        "unload": "unload_special", "item_entries": inventory["dedicated"][name]["entries"],
                        "formats": inventory["dedicated"][name]["formats"]}
        entry = [t for t in targets if ports[t]["available"]]
        arm_ready = devices[arm]["available"]
        if (docked or name not in config["seats"]) and not ports[stop]["available"]:
            entry = []
        if docked:
            lane, queue = "lane." + name, "queue." + name
            approach = {"lane": lane, "lane_available": ports[lane]["available"],
                        "queue": queue, "queue_available": ports[queue]["available"],
                        "dock_available": ports[dock]["available"]}
            if stop != dock:
                # The plate hotel stores a plate only after its arm has reached the handoff.
                approach.update(via=stop, load="store_plate", unload="retrieve_plate")
                if not ports[dock]["available"]:
                    entry = []
        else:
            approach = {"buffer": stop, "buffer_available": arm_ready and ports[stop]["available"]}
        yield name, {"id": name, "stop": index + 1, "dock": dock, "arm": arm,
                     "previous": through + order[index - 1], "next": through + order[(index + 1) % len(order)],
                     **approach,
                     **exchange, "entries": targets, "available": bool(arm_ready and device["available"] and entry),
                     "actions": device["actions"], "zone": device.get("zone")}


def _for_carrier(snapshot, inventory, stations, cid):
    """Match actual seats for items and plates. Racks can only target their station handoff."""
    item = inventory["carriers"][cid]
    kind = item.get("kind")
    for name, row in stations:
        if kind == "rack":
            targets = [row.get("buffer", row["dock"])]
        elif kind in ("insert", "dedicated_plate"):
            targets = row.get("item_entries", ())
        else:
            targets = row["entries"]
        matches = [pid for pid in targets if item["format"] in inventory["ports"][pid]["accepts"]]
        if not matches:
            continue
        ready = [pid for pid in matches if item["port"] != pid
                 and transport.preview_to_port(snapshot, inventory, cid, pid)["available"]]
        yield name, {**row, "carrier": cid, "destinations": matches,
                     "available_destinations": ready, "available": bool(ready)}


def _matches(kind, key, row, p, inventory):
    if p["available"] and not row["available"]:
        return False
    if p["zone"] and p["zone"] not in (row.get("zone"), row.get("from_zone"), row.get("to_zone")):
        return False
    if p["action"] and p["action"] not in row.get("actions", (row.get("action"),)):
        return False
    cid = p["carrier"]
    if not cid:
        return True
    if kind == "stations":
        return row.get("carrier") == cid
    if kind == "routes":
        carrier = inventory["carriers"].get(cid, {})
        return carrier.get("confirmed") and carrier.get("port") == row["from"]
    return (row.get("occupant") if kind == "ports" else key) == cid


def _tag(value):
    return sha256(canonical_json(value).encode()).hexdigest()[:20]


def _cursor(scope, version, filters, offset):
    fields = {"v": 1, "o": offset, "d": version}
    fields["m"] = hmac.digest(scope.encode(), canonical_json([fields, filters]).encode(), "sha256").hex()[:32]
    return "lw1." + base64.urlsafe_b64encode(canonical_json(fields).encode()).decode().rstrip("=")


def _offset(scope, version, filters, cursor, total):
    try:
        value = json.loads(base64.urlsafe_b64decode(cursor[4:] + "=" * (-len(cursor[4:]) % 4)))
        index, stamp = value["o"], value["d"]
    except (KeyError, ValueError, TypeError, RecursionError) as exc:
        raise CatalogQueryError("Invalid cursor") from exc
    if type(index) is not int or not 0 < index < total:
        raise CatalogQueryError("Cursor outside this page range", error_id="CursorOutOfRange")
    if type(stamp) is not str or not cursor.isascii() or not hmac.compare_digest(cursor, _cursor(scope, stamp, filters, index)):
        raise CatalogQueryError("Cursor does not match this session and query")
    if stamp != version:
        raise CatalogQueryError("Inventory has changed", error_id="StaleCursor")
    return index


def _next(p, token):
    words = p["command"].split()
    if words == ["list"] and not p["summary"]:
        words.extend(("--kind", p["kind"]))
    for key in ("action", "zone", "carrier"):
        if p[key]:
            words.extend((f"--{key}", p[key]))
    if p["available"]:
        words.append("--available")
    if p["limit"] != DEFAULT_LIMIT:
        words.extend(("--limit", str(p["limit"])))
    return shlex.join([*words, "--cursor", token])


def _summary(inv):
    counts = {k: len(inv[k]) for k in ("devices", "plates", "ports", "routes")}
    if "handling" in inv:
        counts["carriers"] = len(inv["carriers"])
    return counts


def overview(snapshot):
    """Bound the default world view even when an installation has thousands of slots."""
    inv = _inventory(snapshot)
    queries = ["list", "list --kind plates", "list --kind ports", "lab routes"]
    if snapshot["layout_id"] == CONNECTED_LAYOUT_ID:
        queries.extend([_station_help(snapshot.get("task_version")), _path_help(snapshot.get("task_version"))])
    if snapshot.get("transport_mode") in ("auto", "direct"):
        queries.append(transport.usage(snapshot.get("task_version")))
    if "handling" in inv:
        queries.append("list --kind carriers")
    return {
        **transport.fields(snapshot),
        "device": "world", "layout_id": snapshot["layout_id"], "world_backend": snapshot["world_backend"],
        "time_s": snapshot["time_s"], "time_us": snapshot["time_us"],
        "summary": _summary(inv),
        "models": len({d["asset"] for d in inv["devices"].values()}),
        "sealed": snapshot["sealed"], "budget_remaining": snapshot["budget_remaining"],
        "queries": queries,
    }


def query(snapshot, params, *, scope):
    if not isinstance(scope, str) or not scope.strip():
        raise ValueError("Missing session scope")
    if (snapshot.get("layout_id") == CONNECTED_LAYOUT_ID and type(params) is dict
            and params.get("command") == "lab path"):
        opts = _path_params({k: v for k, v in params.items() if k != "command"}, snapshot.get("task_version"))
        try:
            return transport.trip(snapshot, opts["carrier"], opts["to"])
        except ValueError as exc:
            raise CatalogQueryError(str(exc), "arguments", "InvalidFilter") from None
    multi = transport.carriers_enabled(snapshot.get("layout_id"), snapshot.get("task_version"))
    p = _params(params, multi=multi)
    kind, size, cursor = p["kind"], p["limit"], p.pop("cursor")
    inv = _inventory(snapshot)
    if multi and p["carrier"]:
        from .carrier_rules import resolve_source
        try:
            p["carrier"] = resolve_source(snapshot, p["carrier"])
        except ValueError as exc:
            raise CatalogQueryError(str(exc), "carrier", "InvalidFilter") from None
    if kind == "stations":
        if snapshot.get("layout_id") != CONNECTED_LAYOUT_ID:
            raise CatalogQueryError("Ring not installed", "kind", "InvalidFilter")
        source = _stations(inv, version=snapshot.get("task_version", 3))
        if p["carrier"]:
            source = _for_carrier(snapshot, inv, source, p["carrier"])
    else:
        source = sorted(inv[kind].items())
    rows = [(k, v) for k, v in source if _matches(kind, k, v, p, inv)]
    count = len(rows)
    revision = [snapshot.get("layout_id"), snapshot.get("time_us"), snapshot.get("sealed"), inv]
    if kind == "stations" and p["carrier"]:
        revision.append(snapshot["budget_remaining"])
    version = _tag(revision)
    start = _offset(scope, version, p, cursor, count) if cursor else 0
    window = rows[start:start + size]
    token = _cursor(scope, version, p, start + size) if start + size < count else None
    result = {"summary": _summary(inv),
              kind: dict(window) if kind == "devices" else [row for _, row in window],
              "page": {"kind": kind, "offset": start, "limit": size, "returned": len(window), "total": count,
                       "has_more": bool(token), "next_cursor": token, "next_command": _next(p, token) if token else None}}
    if kind == "stations" and snapshot.get("task_version", 0) >= transport.NAMED_VERSION:
        result["path_query"] = _path_help(snapshot["task_version"])
        if inv.get("docked"):
            result["handoff_location"] = "dock"
        if p["carrier"]:
            result["selected_carrier"] = p["carrier"]
    if snapshot.get("layout_id") == CONNECTED_LAYOUT_ID and p["summary"]:
        result["models"] = len({row["asset"] for row in inv["devices"].values()})
        result["station_query"] = "lab stations"
    if p["summary"] and not start and len(inv["plates"]) == 1:
        plate = next(iter(inv["plates"].values()))
        result["plates"] = [{k: plate[k] for k in ("id", "port", "sealed")}]
    return result
