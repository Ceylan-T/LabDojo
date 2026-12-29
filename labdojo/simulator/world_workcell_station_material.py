"""Material and observation adapters for three timed workcell stations."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from functools import lru_cache
from math import fsum, isfinite
from types import SimpleNamespace

from labdojo.simulator import lineage as lin, sample_state as ss
from labdojo.simulator.labware import Carrier, Well
from labdojo.simulator.liquid_model import rng_for


OPERATIONS = {
    "plate_washer": ("wash_plate", "wash"),
    "powder_dosing_station": ("powder_dose", "dose_powder", "dose"),
    "rgb_imager": ("capture_rgb", "start_capture", "capture"),
}

# Existing synthetic reference for plates without an explicit dye spectrum
# (official_ops_rgb_dye_qc_v1). Plate-specific calibration takes precedence.
SYNTHETIC_DYE_EXTINCTION_450 = 1.2
EMPTY_WELL = Well(0.0, 0.0)


class MaterialOperationError(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


@lru_cache(maxsize=1)
def _catalog():
    from labdojo.simulator.plate_devices import load_catalog

    return load_catalog()


def _selection(params, carrier, key, default):
    values = (params["well"],) if key == "wells" and "well" in params else params.get(key, default)
    if (
        not isinstance(values, (list, tuple))
        or not values
        or any(not isinstance(value, str) or value not in carrier.well_names for value in values)
        or len(set(values)) != len(values)
        or (key == "wells" and "well" in params and "wells" in params)
    ):
        raise MaterialOperationError("InvalidParameter", f"{key} must select distinct positions on the seated carrier")
    return tuple(values)


def _options(params, allowed):
    if any(key not in allowed for key in params):
        raise MaterialOperationError("InvalidParameter", "Unsupported station operation parameter")


def _real(value, bounds, name):
    if type(value) not in (float, int) or not isfinite(value) or not bounds[0] <= value <= bounds[1]:
        raise MaterialOperationError("InvalidParameter", f"{name} is outside the supported range")
    return float(value)


def _has_material(well):
    return bool(well.volume_ul or well.dye_nmol or any(item.amount for item in well.components.values()))


def _components(well):
    amounts = {name: item.amount for name, item in well.components.items() if item.amount}
    if well.dye_nmol:
        amounts[ss.DYE] = well.dye_nmol
    return amounts


def _add_liquid(well, portion):
    temperature = ss.mix_temperature(well.volume_ul, well.temperature_c, portion.volume_ul, portion.temperature_c)
    return replace(
        well, volume_ul=well.volume_ul + portion.volume_ul,
        dye_nmol=well.dye_nmol + portion.dye_nmol, temperature_c=temperature,
        components=ss.combine(well.components, portion.components),
    )


def _drain(well, residual):
    from labdojo.simulator.plate_devices import PlateWasher

    if well.volume_ul <= residual:
        return well, EMPTY_WELL
    after = PlateWasher._drain(well, residual)
    fraction = 1.0 - after.volume_ul / well.volume_ul
    _, taken = ss.split(well.components, fraction)
    return after, Well(
        well.volume_ul - after.volume_ul, well.dye_nmol - after.dye_nmol,
        components=taken, temperature_c=well.temperature_c,
    )


def _held(log, holder, position, well, time_s):
    if not _has_material(well):
        return None
    return lin.held(log, holder, position, well, time_s=time_s, visible=log.agent_view)


def _tag_remaining(log, carrier, position, well, sample):
    if _has_material(well) and sample:
        return lin.tag(well, sample)
    log.clear(carrier.id, position)
    return lin.tag(well, "")


@dataclass(frozen=True)
class _Flow:
    kind: str
    source: str
    target: str
    direction: str
    material: Well
    event_seq: int | None = None


def _record_flows(world, device_id, job_id, flows):
    for flow in flows:
        world.record_material_flow(
            device_id=device_id, job_id=job_id, kind=flow.kind, source=flow.source,
            target=flow.target, direction=flow.direction, volume_ul=flow.material.volume_ul,
            components=_components(flow.material), event_seqs=() if flow.event_seq is None else (flow.event_seq,),
        )


@contextmanager
def _edit_samples(world, locations):
    """Settle and update all participating wells as one clock and lineage transaction."""
    log = world.lineage
    clock_mark = world.clock.snapshot()
    log_mark = log.checkpoint() if log is not None else None
    try:
        with ExitStack() as stack:
            for carrier, names in locations:
                stack.enter_context(world.clock.settled(carrier.plate, names))
            yield
    except Exception:
        world.clock.restore(clock_mark)
        if log is not None:
            log.rollback(log_mark)
        raise


@dataclass(frozen=True)
class Wash:
    plate: Carrier
    buffer: Carrier | None
    waste: Carrier | None
    wells: tuple[str, ...]
    cycles: int
    volume_ul: int
    residual_ul: float
    buffer_temperature_c: float

    @classmethod
    def prepare(cls, world, device, plate, params):
        _options(params, ("cycles", "volume_ul", "wells", "well"))
        config = _catalog()["plate_washer"]["parameters"]
        cycles = params.get("cycles", config["min_cycles"])
        volume = params.get("volume_ul", int(config["min_dispense_ul"]))
        residual = config["max_residual_ul"]
        limit = min(plate.well_capacity_ul - residual, config["max_dispense_ul"])
        if type(cycles) is not int or not config["min_cycles"] <= cycles <= config["max_cycles"]:
            raise MaterialOperationError("InvalidParameter", "cycles is outside the washer range")
        if type(volume) is not int or not config["min_dispense_ul"] <= volume <= limit or volume % config["dispense_increment_ul"]:
            raise MaterialOperationError("InvalidParameter", "Wash volume and residual must fit the well at a supported increment")
        buffer_id = device.carrier_at("wash_buffer")
        waste_id = device.carrier_at("wash_waste")
        plan = cls(
            plate, world.get_carrier(buffer_id) if buffer_id is not None else None,
            world.get_carrier(waste_id) if waste_id is not None else None,
            _selection(params, plate, "wells", plate.well_names), cycles, volume, residual,
            config["buffer_temperature_c"],
        )
        plan._inputs(world)
        return plan

    def _inputs(self, world):
        if self.plate.sealed:
            raise MaterialOperationError("CommandRejected", "Washing requires an unsealed plate")
        plate = world.clock.view(self.plate.plate)
        buffer = (world.clock.view(self.buffer.plate).get(self.buffer.well_names[0], EMPTY_WELL)
                  if self.buffer is not None else None)
        waste = (world.clock.view(self.waste.plate).get(self.waste.well_names[0], EMPTY_WELL)
                 if self.waste is not None else None)
        total_buffer = self.cycles * self.volume_ul * len(self.wells)
        expected_waste = fsum(plate.get(name, EMPTY_WELL).volume_ul for name in self.wells) + total_buffer
        expected_waste -= self.residual_ul * len(self.wells)
        if buffer is not None and buffer.volume_ul < total_buffer:
            raise MaterialOperationError("CommandRejected", "Insufficient wash buffer")
        if waste is not None and waste.volume_ul + expected_waste > self.waste.well_capacity_ul:
            raise MaterialOperationError("CommandRejected", "Insufficient wash waste capacity")
        return plate, buffer, waste

    def finish(self, world, device_id, job_id, zeroed):
        plate, buffer, waste = self._inputs(world)
        buffer_left = buffer
        operations = []
        collected = EMPTY_WELL
        for name in self.wells:
            before = plate.get(name, EMPTY_WELL)
            after, discarded = _drain(before, self.residual_ul)
            supplied = EMPTY_WELL
            for _ in range(self.cycles):
                if buffer_left is None:
                    portion = Well(float(self.volume_ul), 0.0, temperature_c=self.buffer_temperature_c)
                else:
                    buffer_left, portion = _drain(buffer_left, max(0.0, buffer_left.volume_ul - self.volume_ul))
                after, emptied = _drain(_add_liquid(after, portion), self.residual_ul)
                supplied = _add_liquid(supplied, portion)
                discarded = _add_liquid(discarded, emptied)
            collected = _add_liquid(collected, discarded)
            operations.append((name, before, after, supplied, discarded))

        flows = []
        locations = [(self.plate, self.wells)]
        locations.extend((carrier, carrier.well_names) for carrier in (self.buffer, self.waste) if carrier is not None)
        with _edit_samples(world, locations):
            self._commit(world, device_id, job_id, operations, buffer, buffer_left, waste, collected, flows)
        _record_flows(world, device_id, job_id, flows)
        return {
            "cycles_completed": self.cycles, "wells_washed": len(self.wells),
            "buffer_used_ul": self.cycles * self.volume_ul * len(self.wells),
        }, {"waste_ul": collected.volume_ul}

    def _commit(self, world, device_id, job_id, operations, buffer, buffer_left, waste, collected, flows):
        log, time_s = world.lineage, world.time_s
        source = (self.buffer.id, self.buffer.well_names[0]) if self.buffer else (device_id, "wash_buffer")
        sink = (self.waste.id, self.waste.well_names[0]) if self.waste else (device_id, "wash_waste")
        lineage_params = {"op": "wash_plate", "job_id": job_id, "wash_buffer": ":".join(source), "wash_waste": ":".join(sink)}
        waste_inputs = []
        buffer_used = self.cycles * self.volume_ul * len(self.wells)
        buffer_sample = None
        if log is not None:
            if self.buffer is None:
                buffer_sample = log.new_node(origin="station", visible=False)
                log.record("origin", instrument=device_id, time_s=time_s, outputs=((buffer_sample, source, buffer_used),))
            else:
                buffer_sample = _held(log, *source, buffer, time_s)
                buffer_left = _tag_remaining(log, self.buffer, source[1], buffer_left, buffer_sample)
        if self.buffer is not None:
            self.buffer.wells[source[1]] = buffer_left

        for name, before, after, supplied, discarded in operations:
            position = (self.plate.id, name)
            loss_seq = None
            if log is not None:
                prior = _held(log, *position, before, time_s)
                inputs = ((buffer_sample, supplied.volume_ul),)
                if prior:
                    inputs += ((prior, before.volume_ul),)
                parents = tuple(sample_id for sample_id, _ in inputs)
                washed = log.new_node(parents, visible=log.agent_view)
                outputs = ((washed, position, after.volume_ul),)
                if self.waste is not None:
                    effluent = log.new_node(parents, visible=False)
                    outputs += ((effluent, f"{device_id}:{job_id}:effluent:{name}", discarded.volume_ul),)
                    waste_inputs.append((effluent, discarded.volume_ul))
                event = log.record(
                    "transform", instrument=device_id, time_s=time_s, inputs=inputs, outputs=outputs,
                    params=lineage_params, loss_ul=discarded.volume_ul if self.waste is None else 0.0,
                )
                lin.record_well_component_receipts(log, event.seq, washed, "produced", after)
                if self.waste is None:
                    lin.record_well_component_receipts(log, event.seq, prior or buffer_sample, "waste", discarded)
                    loss_seq = event.seq
                after = lin.tag(after, washed)
            self.plate.set_well(name, after)
            flows.extend((
                _Flow("wash_buffer", ":".join(source), ":".join(position),
                      "internal" if self.buffer else "in", supplied),
                _Flow("wash_effluent", ":".join(position), ":".join(sink),
                      "internal" if self.waste else "out", discarded, loss_seq),
            ))

        if self.waste is not None:
            recovered = _add_liquid(waste, collected)
            if log is not None:
                prior = _held(log, *sink, waste, time_s)
                if prior:
                    waste_inputs.insert(0, (prior, waste.volume_ul))
                recovered_sample = log.new_node(tuple(sample_id for sample_id, _ in waste_inputs), visible=log.agent_view)
                event = log.record(
                    "merge" if len(waste_inputs) > 1 else "transfer", instrument=device_id, time_s=time_s,
                    inputs=waste_inputs, outputs=((recovered_sample, sink, recovered.volume_ul),), params=lineage_params,
                )
                lin.record_well_component_receipts(log, event.seq, recovered_sample, "produced", recovered)
                recovered = lin.tag(recovered, recovered_sample)
            self.waste.set_well(sink[1], recovered)


def _powder_mg(well):
    from labdojo.simulator.compound_management.constants import COMPOUND, IMPURITY
    from labdojo.simulator.compound_management.runtime import powder_mass_mg

    if well.volume_ul or well.dye_nmol or any(
        item.amount and (ss.component_type(name).kind != "solute"
                         or (ss.component_type(name).unit != "mg" and name not in (COMPOUND, IMPURITY)))
        for name, item in well.components.items()
    ):
        raise MaterialOperationError("CommandRejected", "The mounted head must hold supported dry powder")
    return powder_mass_mg(well) + fsum(
        item.amount for name, item in well.components.items() if ss.component_type(name).unit == "mg"
    )


@dataclass(frozen=True)
class Dose:
    rack: Carrier
    head: Carrier
    positions: tuple[str, ...]
    target_mg: float
    tolerance: float
    tolerance_mode: str

    @classmethod
    def prepare(cls, world, device, rack, params):
        from labdojo.simulator.compound_management.constants import P
        from labdojo.simulator.compound_management.settings import SETTINGS

        _options(params, ("positions", "target_quantity", "tolerance", "tolerance_mode"))
        head_id = device.carrier_at("dosing_head")
        if head_id is None:
            raise MaterialOperationError("CarrierMissing", "A dosing head must be mounted")
        target_range = P("quantos.target_range_mg")
        tolerance_range = P("quantos.tolerance_range_percent")
        settings = SETTINGS["powder_dosing_station"]
        mode = params.get("tolerance_mode", settings["tolerance_mode"]["default"])
        if mode not in ("+/-", "0/+"):
            raise MaterialOperationError("InvalidParameter", "Unsupported tolerance mode")
        plan = cls(
            rack, world.get_carrier(head_id),
            _selection(params, rack, "positions", rack.well_names[:1]),
            _real(params.get("target_quantity", settings["target_quantity"]["default"]), target_range, "target_quantity"),
            _real(params.get("tolerance", settings["tolerance"]["default"]), tolerance_range, "tolerance") / 100.0,
            mode,
        )
        plan._inputs(world)
        return plan

    def _inputs(self, world):
        if self.rack.sealed:
            raise MaterialOperationError("CommandRejected", "Powder dosing requires an unsealed vial rack")
        source = world.clock.view(self.head.plate).get(self.head.well_names[0], EMPTY_WELL)
        _powder_mg(source)
        return source, world.clock.view(self.rack.plate)

    def finish(self, world, device_id, job_id, zeroed):
        from labdojo.simulator.compound_management.constants import P

        source, rack_wells = self._inputs(world)
        source_name = self.head.well_names[0]
        source_remaining = source
        dosed, rows = [], []
        target = self.target_mg
        low = target * (1.0 - self.tolerance) if self.tolerance_mode == "+/-" else target
        high = target * (1.0 + self.tolerance)
        readability = P("quantos.readability_mg")
        offset = 0.0 if zeroed else rng_for(world.seed, (device_id, self.head.id), "zero_offset").uniform(
            *P("quantos.unzeroed_offset_mg"),
        )
        for position in self.positions:
            random = rng_for(world.seed, (device_id, job_id, position), "dose")
            standard_error = random.gauss(0.0, 1.0)
            if self.tolerance_mode == "0/+":
                standard_error = abs(standard_error)
            requested = max(0.0, target + P("quantos.dose_sd_mg") * standard_error - offset)
            available = _powder_mg(source_remaining)
            transferred_mg = min(available, requested)
            reading = transferred_mg + offset
            shown = round(round(reading / readability) * readability, 2)
            status = "head_empty" if requested > available else (
                "within_tolerance" if low <= reading <= high else "out_of_tolerance"
            )
            rows.append({
                "position": position, "target_quantity_mg": target, "dosed_quantity_mg": shown,
                "tolerance_mg": [round(low, 4), round(high, 4)], "status": status,
                "within_tolerance": status == "within_tolerance",
            })
            if transferred_mg:
                remaining, taken = ss.split(source_remaining.components, transferred_mg / available)
                source_remaining = replace(source_remaining, components=remaining)
                prior = rack_wells.get(position, EMPTY_WELL)
                after = replace(prior, components=ss.combine(prior.components, taken))
                dosed.append((position, prior, after, Well(0.0, 0.0, components=taken), transferred_mg))

        flows = []
        if dosed:
            log = world.lineage
            with _edit_samples(world, ((self.head, self.head.well_names), (self.rack, self.positions))):
                sample = _held(log, self.head.id, source_name, source, world.time_s) if log is not None else None
                for position, prior, after, portion, _ in dosed:
                    if log is not None:
                        after = self._trace(world, device_id, job_id, sample, position, prior, after, portion)
                    # Powder resides in wells whose liquid volume is zero.
                    self.rack.wells[position] = after
                    flows.append(_Flow(
                        "powder_dose", f"{self.head.id}:{source_name}", f"{self.rack.id}:{position}", "internal", portion,
                    ))
                if log is not None:
                    source_remaining = _tag_remaining(log, self.head, source_name, source_remaining, sample)
                self.head.wells[source_name] = source_remaining
            _record_flows(world, device_id, job_id, flows)
        return {
            "dosing_head_id": self.head.id, "positions": rows, "balance_zeroed": zeroed,
        }, {"transferred_mg": {position: mass for position, _, _, _, mass in dosed}}

    def _trace(self, world, device_id, job_id, sample, position, prior, after, portion):
        log, time_s = world.lineage, world.time_s
        prior_sample = _held(log, self.rack.id, position, prior, time_s)
        inputs = ((sample, 0.0),)
        if prior_sample:
            inputs += ((prior_sample, prior.volume_ul),)
        made = log.new_node(tuple(sample_id for sample_id, _ in inputs), visible=log.agent_view)
        event = log.record(
            "merge" if prior_sample else "transfer", instrument=device_id, time_s=time_s, inputs=inputs,
            outputs=((made, (self.rack.id, position), after.volume_ul),), params={"op": "powder_dose", "job_id": job_id},
        )
        lin.record_well_component_receipts(log, event.seq, sample, "transferred", portion)
        lin.record_well_component_receipts(log, event.seq, made, "produced", after)
        return lin.tag(after, made)


@dataclass(frozen=True)
class Capture:
    plate: Carrier
    wells: tuple[str, ...] | None

    @classmethod
    def prepare(cls, world, device, plate, params):
        _options(params, ("wells", "well"))
        if plate.sealed or plate.well_area_mm2 is None:
            raise MaterialOperationError("CommandRejected", "RGB capture requires an unsealed plate with a known well area")
        return cls(plate, _selection(params, plate, "wells", ()) if params else None)

    def finish(self, world, device_id, job_id, zeroed):
        from labdojo.simulator.plate_devices import RGBImager

        plate = self.plate.plate
        settled = world.clock.view(plate)
        names = self.wells if self.wells is not None else tuple(name for name in self.plate.well_names if name in settled)
        extinction = plate.dye_extinction(450) if plate.has_dye_optics(450) else SYNTHETIC_DYE_EXTINCTION_450
        imager = RGBImager(_catalog()["rgb_imager"])
        imager._plate = SimpleNamespace(
            wells=settled, well_area_mm2=plate.well_area_mm2, extinction_per_mM_cm={"450": extinction},
        )
        images = []
        for name in names:
            imager._rng = rng_for(world.seed, (device_id, job_id, name), "rgb_capture")
            image, _ = imager._effect({"command": "start_capture", "parameters": {"well": name}}, 0.0, None)
            images.append(image)
        signal_mean = fsum(settled.get(name, EMPTY_WELL).dye_nmol / max(settled.get(name, EMPTY_WELL).volume_ul, 1.0)
                           for name in names) / max(len(names), 1)
        return {"wells_measured": len(names), "signal_mean": round(signal_mean, 4), "images": images}, {}


PLANS = {"plate_washer": Wash, "powder_dosing_station": Dose, "rgb_imager": Capture}
