"""只读预查整架到站、单件装卸及返回原架原位的路径。"""

from labdojo.cli.units import MAX_TIME_US, to_microseconds, to_seconds

from . import direct, route_plan, transport


def _result(carrier, start, to, remaining, steps=None, *, ready=False):
    # None 表示没有完整路线。空列表表示已在目标位。
    elapsed = None if steps is None else sum(to_microseconds(step["duration_s"]) for step in steps)
    seconds = None if elapsed is None else to_seconds(elapsed)
    moves = len(steps or ())
    costs = {"actions": moves, "moves": moves, "time_s": seconds}
    within = elapsed is not None and elapsed <= MAX_TIME_US and all(
        remaining.get(key) is None or remaining[key] >= value for key, value in costs.items())
    if start is None:
        reason = "unconfirmed_origin"
    elif steps is None:
        reason = "no_route"
    elif not within:
        reason = "insufficient_budget"
    else:
        reason = None if ready else "inaccessible"
    return {"carrier": carrier, "from": start, "to": to, "available": reason is None,
            "duration_s": seconds, "steps": steps or [], "within_budget": within,
            "blocked": reason, "moves": moves}


def _position(ports, cid, row):
    port = row.get("port")
    if (row.get("confirmed") and row.get("id", cid) == cid and port in ports
            and ports[port]["occupant"] == cid
            and not any(pid != port and slot["occupant"] == cid for pid, slot in ports.items())):
        return port
    return None


def _legs(device, handling, home, start, to):
    """只有本工位的交接位连接原架和指定入口。中断后从实际位置继续。"""
    arm, interface = handling["arm"], handling["interface"]
    if start == to:
        return
    if start == home:
        yield arm, "pick_item", home, interface
    elif start != interface:
        yield device, "unload_item", start, interface
    if to == home:
        yield arm, "return_item", interface, home
    elif to != interface:
        yield device, "load_item", interface, to


def _edge(routes, device, action, src, dst):
    matches = [edge for edge in routes.values()
               if (edge["device"], edge["action"], edge["from"], edge["to"]) == (device, action, src, dst)]
    if len(matches) != 1:
        return None
    seconds = matches[0].get("duration_s")
    if (type(seconds) not in (int, float) or not 0 < seconds <= to_seconds(MAX_TIME_US)
            or to_seconds(to_microseconds(seconds)) != seconds):
        return None
    return matches[0]


def preview(inventory, carrier, to, remaining, *, mode):
    """使用已解析的单件 ID 和端口。只允许托架走环线或 direct 外段。"""
    ports, carriers = inventory["ports"], inventory["carriers"]
    if not isinstance(carrier, str) or carrier not in carriers:
        raise ValueError("Unknown carrier")
    if not isinstance(to, str) or to not in ports:
        raise ValueError("Unknown destination port")
    if mode not in transport.MODES:
        raise ValueError("Unknown transport mode")

    item = carriers[carrier]
    rack_id, home = item.get("rack"), item.get("home")
    rack = carriers.get(rack_id, {})
    start, rack_port = _position(ports, carrier, item), _position(ports, rack_id, rack)
    if (start is None or rack_port is None or rack_id == carrier or home not in ports
            or rack.get("rack") or home == rack_port
            or (ports[home]["owner"] in carriers and ports[home]["owner"] != rack_id)):
        return _result(carrier, None, to, remaining)
    if start == to == home:
        return _result(carrier, start, to, remaining, [], ready=True)

    # 在原架上时由目的地选工位。离架后只能使用当前所在工位，不可调来另一台臂。
    anchor = to if start == home else start
    matches = [(name, row) for name, row in inventory.get("handling", {}).items()
               if anchor == row.get("interface") or anchor in row.get("entries", ())]
    missing = _result(carrier, start, to, remaining)
    if len(matches) != 1:
        return missing
    device, handling = matches[0]
    arm, gripper = handling.get("arm"), handling.get("gripper")
    stop, interface = handling.get("dock") or handling["bay"], handling["interface"]
    entries = handling["entries"]
    devices = inventory["devices"]
    if (not all(isinstance(key, str) and key.strip() for key in (arm, gripper))
            or device not in devices or arm not in devices or device == arm
            or item["format"] not in handling["formats"] or rack["format"] not in handling["rack_formats"]
            or len({home, stop, interface, *entries}) != 3 + len(entries)
            or to not in (home, interface, *entries) or (start != home and rack_port != stop)):
        return missing
    for pid, fmt in ((stop, rack["format"]), (home, item["format"]), (interface, item["format"]),
                     (start, item["format"]), (to, item["format"])):
        if pid not in ports or (ports[pid]["accepts"] and fmt not in ports[pid]["accepts"]):
            return missing
        if pid in entries and ports[pid]["owner"] != device:
            return missing

    ready = (item["available"] and rack.get("accessible", rack["available"]) and devices[device]["available"]
             and devices[arm]["available"] and (gripper not in devices or devices[gripper]["available"]))
    if start != home:
        ready = ready and ports[home]["available"] and ports[home]["occupant"] is None
    steps = []
    routes = inventory["routes"]
    if rack_port != stop:
        outer = direct if mode == "direct" else route_plan
        view = {**inventory, "routes": {key: row for key, row in routes.items() if row["action"] == "move_carrier"}}
        trip = outer.preview(view, rack_id, stop, {})
        if trip["duration_s"] is None:
            return missing
        ready = ready and trip["available"]
        steps.extend({**step, "carrier": rack_id} for step in trip["steps"])

    for mover, action, src, dst in _legs(device, handling, home, start, to):
        edge = _edge(routes, mover, action, src, dst)
        if edge is None:
            return missing
        # 初始快照中后续边的源尚空，或架尚未到站。前段已核验这些前提，
        # 每次仍须检查目标空闲、可达。若无前段，必须尊重首边的实时互锁。
        ready = (ready and (bool(steps) or edge["available"])
                 and ports[dst]["available"] and ports[dst]["occupant"] is None)
        steps.append({"carrier": carrier, "device": mover, "action": action, "from": src,
                      "to": dst, "duration_s": edge["duration_s"]})
    return _result(carrier, start, to, remaining, steps, ready=ready)
