"""Layout-local names for command identifiers. Callers select identifier fields explicitly."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
import re


_STATION_PORTS = {"dock", "lane", "queue", "bay", "exchange"}
_MODELS = {
    "absorbance_reader": "clariostar",
    "liquid_handler": "opentrons_flex",
    "liquid_handler_8ch": "opentrons_flex_8ch",
    "liquid_handler_96": "opentrons_flex_96",
}
_ASSAY_STATIONS = {
    "prep": "preparation_station", "cycles": "cycles_station",
    "spectrum": "spectrum_station", "reporter": "reporter_station",
}
_ARM_ASSETS = {
    "plate_mover", "rail_arm", "arx_x5", "ufactory_xarm6",
    "pf400_z750", "pf400_z1160", "pf400_ext_z1160",
}
# These two stops have physical KS4000s but no instrument binding on the legacy line.
_UNBOUND_STOPS = {"dock_ksA": "ks4000_1", "dock_ksB": "ks4000_2"}
_QUALIFIED = re.compile(r"([\w-]+)([./])([\w-]+)")


class AmbiguousName(ValueError):
    """More than one installed instance matches an input spelling."""

    def __init__(self, value: str, options):
        self.options = tuple(sorted(options))
        super().__init__(f"Ambiguous name {value!r}. Specify one of {', '.join(self.options)}")


@dataclass(frozen=True)
class DeviceNames:
    devices: dict[str, str]
    ports: dict[str, str]
    docks: dict[str, str]
    _forward: dict[str, str]
    _reverse: dict[str, set[str]]

    def public(self, value: str) -> str:
        """Map one internal ID, including dynamically created slots and job IDs."""
        if value in self._forward:
            return self._forward[value]
        match = _QUALIFIED.fullmatch(value)
        if not match:
            return value
        owner, sep, part = match.groups()
        if sep == "." and owner in _STATION_PORTS:
            return owner + sep + self._forward.get(part, part)
        return self._forward.get(owner, owner) + sep + part

    def _resolve(self, name: str, prefix="", suffix="") -> str:
        choices = self._reverse.get(name)
        if not choices:
            return name
        if len(choices) > 1:
            raise AmbiguousName(prefix + name + suffix,
                                (prefix + self._forward[key] + suffix for key in choices))
        return next(iter(choices))

    def internal(self, value: str) -> str:
        """Resolve one command ID. An ambiguous model never selects a default instance."""
        if value in self._reverse:
            return self._resolve(value)
        match = _QUALIFIED.fullmatch(value)
        if not match:
            return value
        owner, sep, part = match.groups()
        if sep == "." and owner in _STATION_PORTS:
            station = self._resolve(part, prefix=owner + sep)
            return owner + sep + station if station in self.devices else value
        device = self._resolve(owner, suffix=sep + part)
        if device not in self.devices:
            return value
        if sep == "." and part.startswith(("dock_", "gripper_")):
            part = self._resolve(part, prefix=self.devices[device] + sep)
        return device + sep + part


def _entries(raw):
    if isinstance(raw, Mapping):
        return raw
    entries = {}
    for spec in raw:
        key = spec["id"]
        if key in entries:
            raise ValueError(f"Duplicate layout identifier {key!r}")
        entries[key] = spec
    return entries


def _allocate(stems, aliases):
    """Number equal names by stable internal ID. Reserve existing spellings before assignment."""
    groups = defaultdict(list)
    for key in sorted(stems):
        groups[stems[key]].append(key)
    candidates = {}
    for stem, keys in groups.items():
        for index, key in enumerate(keys, 1):
            preferred = stem if len(keys) == 1 else f"{stem}_{index}"
            candidates[key] = preferred
            aliases[stem].add(key)
            aliases[preferred].add(key)

    result = {}
    for key, preferred in candidates.items():
        name, index = preferred, 1
        while aliases[name] - {key}:
            name = f"{preferred}_{index}"
            index += 1
        aliases[name].add(key)
        result[key] = name
    return result


def _station_arm(key, spec, devices):
    """Use the arm's actual routes, including arms named after models on the expanded ring."""
    if spec["asset"] not in _ARM_ASSETS:
        return None
    params = spec.get("parameters", {})
    routes = params.get("routes", params.get("routes_by_action", {}).get("move_carrier", ()))
    stations = {p[5:] for edge in routes for p in edge if p.startswith("dock.") and p[5:] in devices}
    if len(stations) == 1:
        return next(iter(stations))
    if key in ("armA", "armB") and devices.get(key[-1], {}).get("asset") == "absorbance_reader":
        return key[-1]
    if key.startswith("arm_") and key[4:] in devices:
        return key[4:]
    return None


def _line_names(specs, devices, aliases):
    """Legacy lines expose local dock names, grippers, shared arms and planar movers."""
    stops, parts, slots = {}, {}, {}
    for device, spec in specs.items():
        params = spec.get("parameters", {})
        served = defaultdict(list)
        for dock, config in params.get("docks", {}).items():
            target = dock.removeprefix("dock_")
            if isinstance(config, Mapping) and config.get("instrument"):
                target = config["instrument"].partition(".")[0]
            station = devices.get(target, _UNBOUND_STOPS.get(dock, target))
            stops[dock] = "dock_" + station
            if target in specs:
                asset = specs[target]["asset"]
                aliases["dock_" + _MODELS.get(asset, asset)].add(dock)
                if asset == "absorbance_reader":
                    aliases["dock_reader"].add(dock)
            elif dock in _UNBOUND_STOPS:
                aliases["dock_ks4000"].add(dock)
            if isinstance(config, Mapping) and config.get("arm"):
                served[config["arm"]].append(station)
        for arm, stations in served.items():
            suffix = "_".join(sorted(stations))
            parts[arm] = "arm_" + suffix
            parts["gripper_" + arm] = "gripper_" + suffix
            aliases["arm"].add(arm)
            if suffix in _UNBOUND_STOPS.values():
                aliases["arm_ks4000"].add(arm)
                aliases["gripper_ks4000"].add("gripper_" + arm)
        for index, mover in enumerate(sorted(params.get("initial_movers", {})), 1):
            parts[mover] = f"mover_{index}"
            aliases["mover"].add(mover)
            slots[f"{device}.mover_{mover}"] = f"{devices[device]}.mover_{index}"
    return _allocate(stops, aliases), _allocate(parts, aliases), slots


def build_names(layout: Mapping) -> DeviceNames:
    """Build an isolated vocabulary from a raw layout or an expanded full inventory."""
    if layout.get("id") == "full-v2" and "devices" not in layout:
        from .connected import expand_layout
        layout = expand_layout(layout)
    specs = _entries(layout.get("devices", {}))
    ports = _entries(layout.get("ports") or {})
    aliases = defaultdict(set)
    for key in (*specs, *ports):
        aliases[key].add(key)
    stems, arms = {}, {}
    for key, spec in specs.items():
        asset = spec["asset"]
        aliases[asset].add(key)
        station = _station_arm(key, spec, specs)
        if station:
            arms[key] = station
            continue
        if asset == "synthetic_assay_station":
            stems[key] = _ASSAY_STATIONS.get(key, asset)
        else:
            stems[key] = _MODELS.get(asset, asset)
        if asset == "absorbance_reader":
            aliases["reader"].add(key)
            if key in ("A", "B"):
                aliases["reader_" + key].add(key)

    devices = _allocate(stems, aliases)
    for arm, station in arms.items():
        aliases["arm"].add(arm)
        aliases["arm_" + stems[station]].add(arm)
    devices.update(_allocate({arm: "arm_" + devices[station] for arm, station in arms.items()}, aliases))

    docks, parts, mover_slots = _line_names(specs, devices, aliases)
    port_stems = {}
    for key, spec in ports.items():
        owner, sep, slot = key.partition(".")
        if spec.get("device") and (bound := spec.get("slot_id") or spec.get("asset_port")):
            owner, sep, slot = spec["device"], ".", bound
        if owner in _STATION_PORTS and sep:
            port_stems[key] = owner + "." + devices.get(slot, slot)
        elif owner in devices and sep:
            public_slot = parts.get(slot, slot) if slot.startswith("gripper_") else docks.get(slot, slot)
            port_stems[key] = mover_slots.get(owner + "." + slot, devices[owner] + "." + public_slot)
        else:
            port_stems[key] = key
    named_ports = _allocate(port_stems, aliases)
    docks.update({key: name for key, name in named_ports.items() if key.startswith("dock.")})
    forward = {**devices, **named_ports, **docks, **parts}
    for key in forward:
        aliases[key].add(key)
    for reader in ("A", "B"):
        if aliases.get("reader_" + reader) == {reader}:
            forward["reader_" + reader] = devices[reader]
    return DeviceNames(devices, named_ports, docks, forward, dict(aliases))
