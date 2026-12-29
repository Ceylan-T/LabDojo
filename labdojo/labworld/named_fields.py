"""Project an already public receipt without touching material or task data."""

import re

from .named_arguments import ADDRESSES, translate

_ADDRESS = ADDRESSES | {
    "device_id", "owner", "port_id", "asset_port", "buffer", "via", "previous", "next",
    "active_job", "active_job_id", "job", "job_id", "measurement_id", "plate_location",
    "transfer_port", "source_port", "target_port", "destination_port", "from_port", "to_port",
    "source_dock", "target_dock", "initial_dock", "arm_id", "mover_id", "arm_device", "gridion_device",
    "fraction_plate_port", "lid_port", "interface", "station_arm", "bay", "dock", "lane", "queue", "rack_port",
}
_KEYED = {"devices", "ports", "slots", "holding", "movers", "initial_movers", "docks"}
_ADDRESSES = {"slots", "ports", "reachable_ports", "jobs", "entries", "item_entries", "destinations", "available_destinations",
              "routes", "movers", "docks", "arms"}
_HINTS = {"message", "fix", "preconditions", "brief", "principle", "usage", "reason", "hint"}
# Only render an address in a generated hint where the grammar distinguishes
# it from ordinary language ("A" at the start of a sentence, "reader", etc.).
_TOKEN = re.compile(r"(?<![\w./-])[\w-]+(?:[./][\w-]+)?(?![\w/-])")
_COMMAND = re.compile(r"(?:\b(?:call|read|describe|set|recover|on|entries on|device|station|use|arm|to) |--to )['\"]?$", re.I)


def _hint(text, names):
    def replace(match):
        word = match.group()
        if (word in ("prep", "cycles", "reporter", "spectrum")
                and names.devices.get(word, "").endswith("_station")
                and re.search(r"\b(?:at|or|and) $|, $", text[:match.start()])):
            return names.public(word)
        if ("." in word or "/" in word or word.startswith(("dock_", "gripper_", "arm_"))
                or _COMMAND.search(text[:match.start()]) or word in names.docks
                or (match.start() and text[match.start()-1] in "'\"" and text[match.end():match.end()+1] in ("'", '"'))):
            return names.public(word)
        return word
    return _TOKEN.sub(replace, text)


def _route_id(row, names):
    if all(isinstance(row.get(k), str) for k in ("device", "action", "from", "to")):
        return (f"{names.public(row['device'])}:{row['action']}:"
                f"{names.public(row['from'])}->{names.public(row['to'])}")
    return row["id"]


def project(payload, names):
    """Return a new tree. Preserve plate IDs, asset keys, notes, answers and opaque cursors."""
    def walk(value, key="", parent=""):
        if key in ("_cli_request", "raw_tokens", "answer", "text", "note", "metadata", "source", "wells", "measurements"):
            return value
        if isinstance(value, str):
            # A transfer reports the requested port separately from its actual stop.
            # In a slot inventory, "destination" instead holds a carrier ID.
            if (key in _ADDRESS or key in _ADDRESSES
                    or (key == "destination" and parent == "transfer")
                    or (key in ("value", "enum", "default") and parent in _ADDRESS)):
                return names.public(value)
            return _hint(value, names) if key in _HINTS else value
        if isinstance(value, (list, tuple)):
            if (key in ("slot", "from_slot", "to_slot", "target_slot", "source_slot")
                    and len(value) == 2 and all(isinstance(part, str) for part in value)):
                # Resolve the pair together. A slot label need not identify a device.
                owner, sep, part = names.public(".".join(value)).partition(".")
                if sep:
                    return [owner, part]
            if key in ("argv", "help_argv"):
                return translate(list(value), names.public)
            return [walk(v, key, parent) for v in value]
        if not isinstance(value, dict):
            return value
        data = {}
        for field, item in value.items():
            if field == "id" and key in ("stations", "ports", "devices", "slots"):
                item = names.public(item)
            elif field == "id" and key == "routes":
                item = _route_id(value, names)
            elif field == "instrument" and value.get("action") == "transfer_liquid" and "from_port" in value:
                item = names.public(item)
            elif key == "routes_by_action":
                item = walk(item, "routes")
            else:
                item = walk(item, field, key)
            data[names.public(field) if key in _KEYED else field] = item
        return data
    return walk(payload)
