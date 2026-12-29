"""Single-station response models bound directly to LabWorld wells and deadlines."""

from collections import Counter
from collections.abc import Mapping
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
from math import floor, isfinite
from random import Random

from labdojo.simulator import lineage as lin
from labdojo.simulator import sample_state as ss
from labdojo.simulator.biophysics.constants import _p
from labdojo.simulator.biophysics.instruments_calorimetry import DSC2500, analyze_dsc
from labdojo.simulator.biophysics.settings import check_setting, dsc_settings
from labdojo.simulator import cell_bead_common as neph
from labdojo.simulator.cell_bead_instruments import (
    Nephelometer, precipitating_amount, precipitation_fraction, scatter_response,
)
from labdojo.simulator.labware import Well
from labdojo.simulator.physchem.constants import ICE, SOLIDS
from labdojo.simulator.physchem.instruments_process import FreezeDryer
from labdojo.simulator.physchem.instruments_solid_state import DVS_RH_OFFSET, WAVELENGTH_A, PowderDiffraction, VapourSorption
from labdojo.simulator.physchem.instruments_titration_thermal import (
    KF_DRIFT, KF_GAS_MOISTURE, KarlFischerOven, MeltingPoint, OmnisTitrator, ThermoGravimetric,
)
from labdojo.simulator.physchem.runtime import check
from labdojo.simulator.physchem.thermodynamics import solid_mass_mg
from labdojo.simulator.sample_clock import Conditions, air_temperature
from labdojo.simulator.world_deadlines import seconds_to_us, us_to_seconds


MODELS = {
    "buchi_lyo": FreezeDryer,
    "metrohm_899": KarlFischerOven,
    "metrohm_omnis": OmnisTitrator,
    "mt_mp70": MeltingPoint,
    "nephelostar_plus": Nephelometer,
    "rigaku_xrd": PowderDiffraction,
    "sms_dvs": VapourSorption,
    "ta_tga5500": ThermoGravimetric,
}
CHECK_SETTINGS = {MeltingPoint, PowderDiffraction, VapourSorption, ThermoGravimetric}


class PhyschemResponseError(ValueError):
    """Declared timed input or method error."""

    def __init__(self, error_id, message):
        super().__init__(message)
        self.error_id = error_id


def prepare_settings(asset, params, *, temperature_c, rh, position):
    if not isinstance(params, Mapping):
        raise ValueError("params must be a mapping")
    if asset == "ta_dsc2500":
        specs = dsc_settings(temperature_c)
        extras = {"reference_slot"}
    else:
        specs = MODELS[asset].SETTINGS
        extras = {"wells"} if asset == "nephelostar_plus" else set()
    if asset in ("ta_dsc2500", "metrohm_899", "metrohm_omnis"):
        extras.add("sample_mass_mg")
    unknown = set(params) - set(specs) - extras
    if unknown:
        raise ValueError(f"Unknown method parameters: {sorted(map(str, unknown))}")
    settings = {name: deepcopy(spec.get("default")) for name, spec in specs.items()}
    if asset == "sms_dvs":
        if "temperature" not in params:
            settings["temperature"] = check("temperature", specs["temperature"], temperature_c)
        if "rh_steps" not in params:
            settings["rh_steps"] = check("rh_steps", specs["rh_steps"], [rh * 100])
    elif asset == "buchi_lyo":
        settings["product_sensor"] = int(position)
    for name, value in params.items():
        if name == "sample_mass_mg" and (
            type(value) not in (int, float) or not isfinite(value) or value <= 0
        ):
            raise ValueError("sample_mass_mg must be a finite positive measurement")
        if name in extras:
            settings[name] = deepcopy(value)
        elif asset == "ta_dsc2500":
            settings[name] = check_setting(name, specs[name], value)
        else:
            settings[name] = check(name, specs[name], value)
    if asset != "ta_dsc2500" and MODELS[asset] in CHECK_SETTINGS:
        MODELS[asset].check_settings(settings)
    if asset == "buchi_lyo" and not any(step["phase"] == "primary" for step in settings["steps"]):
        raise ValueError("A freeze-drying method requires a primary step")
    return settings


class MaterialReceipt:
    """Exact operation-level exchanges with one managed carrier well."""

    def __init__(self, carrier_id, well_name):
        self.carrier_id = carrier_id
        self.well_name = well_name
        self.amounts = Counter()
        self.liquids = Counter()

    def __call__(self, direction, kind, component, amount):
        if amount > 0:
            self.amounts[direction, kind, component] += amount

    def liquid(self, direction, kind, volume_ul):
        if volume_ul > 0:
            self.liquids[direction, kind] += volume_ul

    def discard(self, well):
        self.liquid("out", "spent_sample", well.volume_ul)
        self("out", "spent_sample", ss.DYE, well.dye_nmol)
        for mapping in (well.components, well.surface_components):
            for name, item in mapping.items():
                self("out", "spent_sample", name, item.amount)

    def commit(self, world, device_id, job_id, event_seq=None):
        groups = {key: {} for key in self.liquids}
        for (direction, kind, component), amount in self.amounts.items():
            groups.setdefault((direction, kind), {})[component] = amount
        well_ref = f"{self.carrier_id}/{self.well_name}"
        for (direction, kind), amounts in groups.items():
            vessel = f"{device_id}/{kind}"
            if direction == "out":
                source, target = well_ref, vessel
            else:
                source, target = vessel, well_ref
            world.record_material_flow(
                device_id=device_id, job_id=job_id, kind=kind, source=source, target=target,
                direction=direction, volume_ul=self.liquids[direction, kind], components=amounts,
                event_seqs=(event_seq,) if event_seq is not None and kind == "spent_sample" else (),
            )


def _nonempty(well):
    return well.volume_ul > 0 or solid_mass_mg(well) > 0


def _nephelometry(wells, settings, duration, *, seed, ctx):
    rows, changes = [], {}
    selected = settings.get("wells", list(wells))
    interval = settings["cycle_time"]
    cycles = min(settings["number_of_cycles"], int(duration // interval))

    def fraction_at(elapsed):
        now = floor((ctx.started_s + elapsed) / neph.NEPH_GRID) * neph.NEPH_GRID
        return precipitation_fraction(max(0.0, now - ctx.started_s))

    final_fraction = fraction_at(min(duration, settings["number_of_cycles"] * interval))
    for name in selected:
        well = wells.get(name)
        if well is None or well.volume_ul <= well.droplet_ul:
            continue
        trace, onset = [], None
        for cycle in range(1, cycles + 1):
            elapsed = cycle * interval
            updated = neph.PRECIPITATION.apply(well, fraction=fraction_at(elapsed))
            noise = Random(f"neph-readout:{seed}:{ctx.job_id}:{name}:{cycle}")
            signal, saturated, excess = scatter_response(updated, settings, noise)
            trace.append({"elapsed_s": elapsed, "scatter_rnu": signal, "saturated": saturated})
            if onset is None and not saturated and excess >= settings["onset_threshold"]:
                onset = elapsed
        changes[name] = (neph.PRECIPITATION.apply(well, fraction=final_fraction),
                         precipitating_amount(well, final_fraction))
        rows.append({"well": name, "trace": trace, "precipitation_onset_s": onset})
    if not rows:
        raise PhyschemResponseError("InsufficientSample", "The method requires a liquid sample")
    return {"rows": rows}, changes


def _single_response(asset, device_id, ctx, well, settings, noise, material, *, seed, elapsed, capacity):
    position = int(ctx.slot_id)
    sample = {"position": position, "container_id": ctx.carrier_id}
    weighed = settings.get("sample_mass_mg")

    if asset == "metrohm_omnis":
        auxiliary = settings["auxiliary_volume"] * 1000
        if well.volume_ul + auxiliary > capacity:
            raise PhyschemResponseError("CapacityExceeded", "The auxiliary liquid would overfill the beaker")
        if well.volume_ul <= 0 and settings["auxiliary_volume"] <= 0:
            raise PhyschemResponseError("InsufficientSample", "Titration requires a liquid phase")
        result = OmnisTitrator.simulate_titration(
            ctx.op, well, weighed, settings, noise, stop_s=elapsed,
        )
        titrant = result.pop("_titrant_ml", 0.0)
        if ctx.op == "titrate":
            material.liquid("in", "auxiliary_solution", auxiliary)
            material.liquid("in", "titrant_solution", titrant * 1000)
            material.liquid("out", "titration_liquid_waste", auxiliary + titrant * 1000)
            material.discard(well)
            updated = Well(0.0, 0.0)
        elif result["status"] != "time_limit" and auxiliary:
            material.liquid("in", "auxiliary_solution", auxiliary)
            updated = replace(well, volume_ul=well.volume_ul + auxiliary)
        else:
            updated = well
        return updated, {"samples": [sample | result], "titrant_concentration_mol_l": settings["titrant_concentration"]}, titrant
    if asset == "metrohm_899":
        drift = Random(f"{seed}:{device_id}:drift").uniform(*KF_DRIFT)
        drift += KF_GAS_MOISTURE * settings["gas_flow"] / 50.0
        if drift >= settings["start_drift"]:
            raise PhyschemResponseError("CommandRejected", "The initial drift exceeds the method limit")
        result = KarlFischerOven.simulate_water(
            well, weighed, settings, drift, noise, stop_s=elapsed, material=material,
        )
        updated = result.pop("_final")
        result.pop("_evolved")
        return updated, {"conditioning": {"drift_ug_min": round(drift, 2), "ok": True},
                         "samples": [sample | result]}, None
    if asset == "mt_mp70":
        residue, _, result = MeltingPoint.simulate_capillary(well, settings, elapsed, noise, material=material)
        material.discard(residue)
        return Well(0.0, 0.0), {"capillaries": [sample | result],
                                "heating_rate_c_min": settings["heating_rate"]}, None
    if asset == "ta_tga5500":
        updated, _, curve, initial = ThermoGravimetric.simulate_thermogram(
            well, settings, elapsed, noise, material=material,
        )
        result = sample | {"initial_mass_mg": round(initial, 4), "curve": curve,
                           "residue_percent": curve[-1]["weight_percent"] if curve else 100.0,
                           "steps": ThermoGravimetric.steps(curve, initial)}
        return updated, {"samples": [result], "purge_gas": settings["purge_gas"]}, None
    if asset == "sms_dvs":
        offset = Random(f"{seed}:{device_id}:rh").uniform(*DVS_RH_OFFSET)
        stages = VapourSorption.simulate_stages(well, settings, offset, stop_s=elapsed)
        updated, result = VapourSorption.measure_stages(
            well, stages, elapsed, settings["temperature"], noise, material=material,
        )
        return updated, result, None
    if asset == "rigaku_xrd":
        angles, counts, count_s = PowderDiffraction.simulate_pattern(
            well, ctx.carrier_id, settings, seed, Random(f"{seed}:{ctx.job_id}:counts").gauss, stop_s=elapsed,
        )
        result = sample | {"two_theta_deg": [round(a, 4) for a in angles], "intensity_counts": counts,
                           "counting_time_s": round(count_s, 6), "peaks": PowderDiffraction.find_peaks(angles, counts)}
        return well, {"samples": [result], "wavelength_a": WAVELENGTH_A}, None
    raise AssertionError(asset)


def _commit_well(world, carrier, name, old, updated, material, device_id, ctx):
    log = world.lineage
    if updated == old:
        return
    event_seq = None
    if log is not None and (node := old.sample_id or log.at(carrier.id, name)) and log.owns(node):
        consumed = not (updated.volume_ul or updated.components or updated.surface_components)
        outputs = []
        if not consumed:
            new_node = log.new_node((node,), visible=log.agent_view)
            updated = lin.tag(updated, new_node)
            outputs.append((new_node, (carrier.id, name), updated.volume_ul))
        event = log.record("consume" if consumed else "transform", instrument=device_id, time_s=world.time_s,
                           inputs=((node, old.volume_ul),), outputs=outputs,
                           params={"op": ctx.op, "job_id": ctx.job_id},
                           loss_ul=old.volume_ul if consumed else 0.0)
        if consumed:
            for (direction, kind, component), amount in material.amounts.items():
                if direction == "out" and kind == "spent_sample":
                    log.record_component_receipt(
                        event.seq, node, "consumed", component, ss.component_type(component).unit, amount,
                    )
            log.clear(carrier.id, name)
            event_seq = event.seq
    carrier.plate.wells[name] = updated
    material.commit(world, device_id, ctx.job_id, event_seq=event_seq)


def complete_method(world, asset, device_id, ctx, elapsed):
    if asset == "ta_dsc2500":
        return ctx.response.result(), None
    rng = Random(f"{world.seed}:{device_id}:{ctx.job_id}:noise")
    def noise(sd):
        return rng.gauss(0.0, sd)

    settings = ctx.response
    carrier = world.get_carrier(ctx.carrier_id)
    with ExitStack() as stack:
        wells = stack.enter_context(world.clock.settled(carrier.plate))
        if asset == "nephelostar_plus":
            result, changes = _nephelometry(wells, settings, elapsed, seed=world.seed, ctx=ctx)
            for name, (updated, amount) in changes.items():
                material = MaterialReceipt(carrier.id, name)
                material("out", "precipitation", neph.COMPOUND, amount)
                material("in", "precipitation", neph.PRECIPITATE, amount * neph.MW_MG_NMOL)
                _commit_well(world, carrier, name, wells[name], updated, material, device_id, ctx)
            return result, None
        if asset == "buchi_lyo":
            carriers = [world.get_carrier(cid) for cid in ctx.secondary_carriers]
            all_wells = [wells, *(stack.enter_context(world.clock.settled(c.plate)) for c in carriers)]
            return _dry(world, device_id, ctx, elapsed, noise, [carrier, *carriers], all_wells, settings), None
        well = wells.get("A1", Well(0.0, 0.0))
        if not _nonempty(well) and asset != "metrohm_899":
            raise PhyschemResponseError("InsufficientSample", "The selected position holds no sample")
        if asset in ("rigaku_xrd", "sms_dvs", "mt_mp70") and not any(well.amount(name) for name in SOLIDS):
            raise PhyschemResponseError("InsufficientSample", "The selected position requires a solid sample")
        if asset == "ta_tga5500" and solid_mass_mg(well) <= 0:
            raise PhyschemResponseError("InsufficientSample", "The thermogram requires a mass in the thermal model")
        material = MaterialReceipt(carrier.id, "A1")
        updated, result, consumable = _single_response(
            asset, device_id, ctx, well, settings, noise, material, seed=world.seed, elapsed=elapsed,
            capacity=carrier.format_spec.well_capacity_ul,
        )
        _commit_well(world, carrier, "A1", well, updated, material, device_id, ctx)
        return result, consumable


def _dry(world, device_id, ctx, elapsed, noise, carriers, all_wells, settings):
    starting = [wells.get("A1", Well(0.0, 0.0)) for wells in all_wells]
    if any(w.volume_ul > 0 for w in starting):
        raise PhyschemResponseError("CommandRejected", "Freeze drying requires frozen vials")
    if sum(w.amount(ICE) for w in starting) > 5e6:
        raise PhyschemResponseError("CapacityExceeded", "The frozen load exceeds the condenser capacity")
    material = [MaterialReceipt(carrier.id, "A1") for carrier in carriers]

    def collect(index, component, amount):
        material[index]("out", "condenser_water", component, amount)

    simulation = FreezeDryer.simulate_drying(
        starting, ctx.response_slots, settings, noise, stop_s=elapsed, official_ops=True, removed_water=collect,
    )
    for carrier, well, updated, receipt in zip(carriers, starting, simulation["wells"], material, strict=True):
        _commit_well(world, carrier, "A1", well, updated, receipt, device_id, ctx)
    end = simulation["primary_end_s"]
    return {"log": simulation["log"], "events": simulation["events"],
            "primary_drying_end_min": None if end is None else round(end / 60.0, 2)}


class DSCRecording:
    def __init__(self, world, device_id, ctx, settings, temperature_c, purged):
        self.world = world
        self.device_id = device_id
        self.ctx = ctx
        self.settings = settings
        self.pieces, _ = DSC2500._program(settings["segments"], temperature_c, ctx.started_s)
        self.rng = Random(f"{world.seed}:{device_id}:{ctx.job_id}:noise")
        flatness = _p("dsc.baseline_flatness_uw")
        self.bow = self.rng.uniform(-flatness, flatness)
        self.oxidative = not purged
        self.active_conditions = Conditions(temperature_c=temperature_c)
        self.previous = None
        self.traces = {}
        self.pan_limit = any(max(piece[2:4]) > _p("dsc.hermetic_max_c") for piece in self.pieces)

    def initialize(self):
        for cid in (self.ctx.carrier_id, *self.ctx.secondary_carriers):
            plate = self.world.get_carrier(cid).plate
            with self.world.clock.settled(plate, "A1") as wells:
                well = wells.get("A1")
                if well is not None and well.volume_ul > 0 and well.temperature_c is None:
                    plate.wells["A1"] = replace(well, temperature_c=self.active_conditions.temperature_c)
        self.bind(self.active_conditions)

    def bind(self, conditions):
        self.active_conditions = conditions
        for cid in (self.ctx.carrier_id, *self.ctx.secondary_carriers):
            plate = self.world.get_carrier(cid).plate
            self.world.clock.set_conditions(plate, lambda cond=conditions: cond, settle=True)

    def phases(self):
        phases = []
        interval = self.settings["sampling_interval"]
        for piece in self.pieces:
            start, end, _, _, _, recorded = piece
            limit = min(end, self.ctx.deadline_s)
            if start >= limit:
                break
            phases.append((seconds_to_us(start, name="DSC start"), self._begin_piece(piece)))
            if recorded:
                count = floor((limit - start) / interval + 1e-9)
                if len(phases) + count > 20000:
                    raise ValueError("The DSC method requires a longer sampling interval")
                for index in range(1, count + 1):
                    at_us = seconds_to_us(start + index * interval, name="DSC acquisition")
                    phases.append((at_us, self._observe(piece)))
        return phases

    def _pans(self):
        return [self.world.clock.view(self.world.get_carrier(cid).plate).get("A1")
                for cid in (self.ctx.carrier_id, *self.ctx.secondary_carriers)]

    def _state(self, time_s):
        wells = self._pans()
        ref = wells[1] if len(wells) == 2 else None
        return time_s, DSC2500._pan_state(wells[0]), DSC2500._pan_state(ref)

    def _begin_piece(self, piece):
        def begin(_job, at_us):
            t0, t1, start, end, _, _ = piece
            conditions = Conditions(temperature_c=end) if start == end else Conditions(
                temperature_c=end, ramp=(t0, start, abs(end - start) / (t1 - t0)),
            )
            self.bind(conditions)
            self.previous = self._state(us_to_seconds(at_us))
        return begin

    def _observe(self, piece):
        def observe(_job, at_us):
            now = us_to_seconds(at_us)
            sample = self._state(now)
            temp = air_temperature(self.active_conditions, now)
            if self.pan_limit and sample[1][0]:
                return
            flow = DSC2500.heat_flow(sample, self.previous, temp, self.rng.gauss,
                                    bow=self.bow, oxidative=self.oxidative)
            self.previous = sample
            trace = self.traces.setdefault(piece[4], {"time_s": [], "temperature_c": [], "heat_flow_mw": []})
            trace["time_s"].append(now - self.ctx.started_s)
            trace["temperature_c"].append(temp)
            trace["heat_flow_mw"].append(flow)
        return observe

    def result(self):
        if self.pan_limit and self._state(self.world.time_s)[1][0]:
            raise PhyschemResponseError("PanLimit", "The recorded program exceeds the sealed liquid pan limit")
        pans = self._pans()
        if pans[0] is None or not _nonempty(pans[0]):
            raise PhyschemResponseError("InsufficientSample", "The DSC sample pan is empty")
        # The native calorimeter uses liquid volume in its heat-capacity term.
        # A dry pan can complete the program, but an empty-pan baseline would
        # falsely imply that its heat flow had been measured.
        if any(pan is not None and pan.volume_ul <= 0 and solid_mass_mg(pan) > 0 for pan in pans):
            return {
                "measurement_status": "unsupported_sample",
                "segments": [
                    {"segment": i + 1, "type": self.settings["segments"][i]["type"],
                     "time_s": trace["time_s"], "temperature_c": trace["temperature_c"], "heat_flow_mw": None}
                    for i, trace in self.traces.items()
                ],
                "transitions": [],
            }
        traces, transitions = [], []
        for index, trace in self.traces.items():
            spec = self.settings["segments"][index]
            rate = spec.get("rate", 0)
            traces.append({"segment": index + 1, "type": spec["type"], "rate_c_min": rate, **trace})
            if spec["type"] == "Ramp" and trace["temperature_c"][-1] > trace["temperature_c"][0]:
                transitions.append({"segment": index + 1, "rate_c_min": rate,
                                    **analyze_dsc(trace["time_s"], trace["temperature_c"], trace["heat_flow_mw"],
                                                  self.settings.get("sample_mass_mg"))})
        return {"segments": traces, "transitions": transitions}
