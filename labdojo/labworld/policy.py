"""An example policy using only observations available to the agent."""


def reader_route(devices, routes, wavelength_nm):
    """Choose the earliest completion from the public equipment and route responses."""
    compatible = []
    for route in routes:
        name = route["to"].rsplit(".", 1)[0]
        dev = devices.get(name)
        if not dev or wavelength_nm not in dev["wavelengths_nm"] or not dev["tray_open"]:
            continue
        ready = (dev.get("active_deadline_s") or 0) if not dev["available"] else 0
        if not route["available"] and not ready:
            continue
        compatible.append((ready + route["duration_s"] + dev["seconds_per_read"], name, ready, route))
    if not compatible:
        return None
    _, device, ready, route = min(compatible, key=lambda item: (item[0], item[1], item[3]["id"]))
    return device, ready, route


def reference(view):
    events = view["events"]
    carrier, well = (view["parameters"][k] for k in ("carrier", "well"))
    if not events:
        return {"action": {"command": "list", "action": "read_absorbance"}}
    if len(events) == 1:
        return {"action": {"command": "routes", "action": "move_carrier", "carrier": carrier}}
    devices = events[0]["observation"]["devices"]
    routes = events[1]["observation"]["routes"]
    choice = reader_route(devices, routes, 450)
    if choice is None:
        return {"submit": {}}
    device, ready, route = choice
    last = events[-1]["observation"]
    previous = events[-1]["action"]
    if previous["command"] == "routes" and ready:
        return {"action": {"command": "wait", "duration_s": ready}}
    if previous["command"] == "routes" or "duration_s" in previous:
        return {"action": {"command": "call", "device": route["device"], "name": "move_carrier",
                           "args": {"carrier": carrier, "to": route["to"]}}}
    if previous.get("name") == "move_carrier":
        return {"action": {"command": "call", "device": device, "name": "close_tray", "args": {}}}
    if previous.get("name") == "close_tray":
        return {"action": {"command": "call", "device": device, "name": "read_absorbance",
                           "args": {"wavelength_nm": 450, "wells": [well]}}}
    if previous.get("name") == "read_absorbance":
        return {"action": {"command": "wait", "job": last["job"]}}
    if previous["command"] == "wait" and last["progress"]["status"] == "completed":
        return {"action": {"command": "result", "job": previous["job"]}}
    if previous["command"] == "result":
        reading = last["measurements"][0]
        if reading["status"] == "ok":
            return {"submit": {"carrier": last["plate_id"], "well": reading["well"], "job": last["job"],
                               "od": reading["absorbance_od"]}}
    return {"submit": {}}
