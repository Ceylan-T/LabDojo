"""Public empty-plate exercise. LabWorld owns the plate and all transitions."""


def grade(state, events, answer):
    target = {"carrier": "P1", "to": "clariostar_2.tray"}
    moved = any(event["action"].get("command") == "transfer"
                and event["action"].get("carrier") == target["carrier"]
                and "error" not in event["observation"] for event in events)
    arrived = state["carrier_ports"]["P1"] == ["clariostar_2", "tray"]
    passed = moved and arrived and state["material_conserved"] and answer == target
    return {"passed": passed, "score": int(passed), "details": {"arrived": arrived}}


def reference(view):
    target = view["parameters"]
    if not view["events"]:
        return {"action": {"command": "path", **target}}
    if view["events"][-1]["action"]["command"] == "path":
        return {"action": {"command": "transfer", **target}}
    return {"submit": target}
