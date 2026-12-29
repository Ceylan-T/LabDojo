"""只读查询公开库存中已声明的载具搬运路线。"""

from heapq import heappop, heappush

from labdojo.cli.units import MAX_TIME_US, to_microseconds, to_seconds

from labdojo.cli.unified_metered import MOVE_ACTIONS as _ACTIONS
from .transport import INDEX_ACTIONS, PICK_ACTIONS

_STEP_FIELDS = ("device", "action", "from", "to", "duration_s")
_MAX_DURATION_S = to_seconds(MAX_TIME_US)


def _shortest(edges, start, target):
    """先比较总微秒数，再比较步数。同分按端口出队顺序和路线 ID 决定。"""
    best = {start: (0, 0)}
    previous = {}
    queue = [(0, 0, start)]
    while queue:
        elapsed, hops, here = heappop(queue)
        if (elapsed, hops) != best[here]:
            continue
        if here == target:
            steps = []
            while here != start:
                edge = previous[here]
                steps.append({key: edge[key] for key in _STEP_FIELDS})
                here = edge["from"]
            steps.reverse()
            return to_seconds(elapsed), steps
        for duration, edge in edges.get(here, ()):
            dest = edge["to"]
            cost = elapsed + duration, hops + 1
            if dest not in best or cost < best[dest]:
                best[dest] = cost
                previous[dest] = edge
                heappush(queue, (*cost, dest))
    return None, []


def plan(inventory: dict, carrier: str, to: str) -> dict:
    """在 catalog._inventory 的投影上优先找当前可走的路径，受阻时返回静态路径。"""
    ports, carriers = inventory["ports"], inventory["carriers"]
    if not isinstance(carrier, str) or carrier not in carriers:
        raise ValueError("Unknown carrier")
    if not isinstance(to, str) or to not in ports:
        raise ValueError("Unknown destination port")
    item = carriers[carrier]
    start = item["port"] if item["confirmed"] else None
    result = {"carrier": carrier, "from": start, "to": to, "available": False, "duration_s": None, "steps": []}
    if start not in ports or ports[start]["occupant"] != carrier:
        return {**result, "from": None}
    if start == to:
        return {**result, "available": True, "duration_s": 0.0}

    compatible = {pid for pid, port in ports.items() if not port["accepts"] or item["format"] in port["accepts"]}
    ready, static = {}, {}
    for key in sorted(inventory["routes"]):
        edge = inventory["routes"][key]
        src, dst = edge["from"], edge["to"]
        if edge["action"] not in _ACTIONS or src not in compatible or dst not in compatible:
            continue
        if "handling" in inventory:
            # A fixture changes custody, not just position. It is not an
            # ordinary through-edge for a free item or a plate.
            if (edge["action"] in PICK_ACTIONS or edge["action"] in INDEX_ACTIONS
                    or item.get("kind") == "insert"):
                continue
        seconds = edge["duration_s"]
        if type(seconds) not in (int, float) or not 0 < seconds <= _MAX_DURATION_S:
            continue
        duration = to_microseconds(seconds)
        if to_seconds(duration) != seconds:
            continue
        static.setdefault(src, []).append((duration, edge))

        # 起点已被本板占用，能否取出看载具。其余源端口已在上一段作为空目标核验，
        # 快照的路线可用标记会因尚未放入本板而为假。
        if src == start and not (item["available"] and item.get("packed", True) and edge["available"]):
            continue
        if (edge.get("arm_ready", True) and inventory["devices"][edge["device"]]["available"]
                and ports[dst]["available"]
                and ports[dst]["occupant"] is None):
            ready.setdefault(src, []).append((duration, edge))

    duration_s, steps = _shortest(ready, start, to)
    if not steps:
        duration_s, steps = _shortest(static, start, to)
    else:
        result["available"] = True
    return {**result, "duration_s": duration_s, "steps": steps}


def preview(inventory, carrier, to, remaining):
    """按当前公开状态估算逐跳搬运预算。无预订，不含开门、等待或后续读数。"""
    result = plan(inventory, carrier, to)
    seconds = result["duration_s"]
    costs = {"moves": len(result["steps"]), "actions": len(result["steps"]), "time_s": seconds}
    within = seconds is not None and all(
        remaining.get(key) is None or remaining[key] >= value for key, value in costs.items())
    if not result["from"]:
        reason = "unconfirmed_origin"
    elif seconds is None:
        reason = "no_route"
    elif not within:
        reason = "insufficient_budget"
    elif not result["available"]:
        reason = "inaccessible"
    else:
        reason = None
    return {**result, "available": reason is None, "within_budget": within,
            "blocked": reason, "moves": costs["moves"]}
