"""把空托架的实体架位接到 LabWorld。只管理器皿归属，不转移内容物。"""

from collections.abc import Mapping
from types import MappingProxyType

from labdojo.simulator.lab_world import UNREGISTERED_LOCATION, CarrierDescriptor, LabWorld, SlotCapability
from labdojo.simulator.labware import Carrier, RackCarrier
from labdojo.simulator.station_protocol import DeviceFault
from labdojo.simulator.transfer_station import FORMATS, RACK_INSERTS
from labdojo.simulator.world_slots import OCCUPIED


def _formats(rack: RackCarrier) -> tuple[str, ...]:
    """注册表限制和具体架子的限制须同时成立，空元组在世界槽中会被解释为通配。"""
    allowed = rack.accepted_child_formats
    formats = tuple(fmt for fmt in RACK_INSERTS[rack.format]
                    if (fmt in allowed if allowed is not None
                        else FORMATS[fmt].footprint in rack.accepted_child_footprints))
    if not formats:
        raise ValueError("Rack accepts no registered inserts")
    return formats


def validate_mount(world: LabWorld, rack: RackCarrier, seats: Mapping[str, Carrier]) -> None:
    """在建场时校验整个清单。空器皿使用 transfer_station.make_carrier 的无孔数据初态。"""
    if not isinstance(rack, RackCarrier) or rack.format not in RACK_INSERTS:
        raise ValueError("Expected a supported SBS rack")
    if world.carriers.get(rack.id) is not rack or world.carrier_record(rack.id).state != OCCUPIED:
        raise ValueError("Register and seat the original rack first")
    if rack.loaded_carriers() or rack.wells or rack.format_spec != FORMATS[rack.format]:
        raise ValueError("Expected an empty rack with its registered geometry")
    if world.has_device(rack.id) or world.device_slots(rack.id):
        raise ValueError("Rack host ID is already in use")
    if not isinstance(seats, Mapping) or not seats.keys() <= set(rack.rack_slot_names):
        raise ValueError("Use the exact seat names of this rack")

    formats = _formats(rack)
    used = set(world.carriers) | set(world.devices)
    for child in seats.values():
        if not isinstance(child, Carrier) or isinstance(child, RackCarrier):
            raise ValueError("Expected an individual insert, not a nested rack")
        if child.id in used or child.plate.id != child.id or world.device_slots(child.id):
            raise ValueError("Duplicate or inconsistent insert identity")
        if child.location != UNREGISTERED_LOCATION or child.wells:
            raise ValueError("Expected a free, empty insert")
        if (child.format not in formats or child.format_spec != FORMATS[child.format]
                or not rack.accepts_child(child)):
            raise ValueError("Incompatible rack and insert formats")
        used.add(child.id)


class RackHost:
    """被动托管架位。原件绑定固定，实时占位只来自 RackCarrier。"""

    def __init__(self, world: LabWorld, rack: RackCarrier, seats: Mapping[str, Carrier]):
        self.id = rack.id
        self.rack = rack
        self._world = world
        self._originals = dict(seats)
        self.homes = MappingProxyType({child.id: seat for seat, child in self._originals.items()})
        self._registering = None

    def position_names(self) -> tuple[str, ...]:
        return self.rack.rack_slot_names

    def slot_capabilities(self) -> tuple[SlotCapability, ...]:
        formats = _formats(self.rack)
        return tuple(SlotCapability(seat, formats) for seat in self.position_names())

    def host_slot_occupant(self, position: str) -> str | None:
        child = self.rack.child_at(position)
        if child is None:
            return None
        if child is not self._originals.get(position):
            raise RuntimeError("Unverified insert identity")
        return child.id

    @property
    def positions(self) -> dict[str, str | None]:
        return {seat: self.host_slot_occupant(seat) for seat in self.position_names()}

    def inspect(self) -> dict:
        return {"device_id": self.id, "state": "idle", "positions": self.positions}

    def truth(self) -> dict:
        return self.inspect()

    def _original(self, seat: str, carrier: CarrierDescriptor) -> Carrier:
        if not isinstance(carrier, CarrierDescriptor):
            raise DeviceFault("CommandRejected", "Use a world carrier descriptor")
        if (self._world.carriers.get(self.id) is not self.rack
                or self._world.carrier_record(self.id).state != OCCUPIED):
            raise DeviceFault("DeviceBusy", "Rack is not confirmed at a stationary slot")
        child = self._originals.get(seat)
        if child is None or carrier.id != child.id:
            raise DeviceFault("CommandRejected", "Return the original insert to its own rack seat")
        if self._world.carriers.get(child.id, self._registering) is not child:
            raise DeviceFault("CarrierMissing", "Original insert is no longer registered")
        if carrier.format != child.format:
            raise DeviceFault("WrongFormat", "Insert format does not match its rack seat")
        return child

    def check_load(self, slot_id: str, carrier: CarrierDescriptor) -> None:
        self._original(slot_id, carrier)
        if self.rack.child_at(slot_id) is not None:
            raise DeviceFault("PositionOccupied", "Rack seat is occupied")

    def check_unload(self, slot_id: str, carrier: CarrierDescriptor) -> None:
        if self.rack.child_at(slot_id) is not self._original(slot_id, carrier):
            raise DeviceFault("CarrierMissing", "Rack seat does not hold the original insert")

    def place(self, position: str, carrier: CarrierDescriptor) -> str:
        """仅由世界交接与恢复回调调用，交接后由世界重新观测架位。"""
        self.check_load(position, carrier)
        child = self._originals[position]
        # 世界提交前仍可能投影旧位置。实体架要求接收已从源位释放的对象。
        previous = child.location
        child._set_location(UNREGISTERED_LOCATION)
        try:
            self.rack.load_into_rack(position, child)
        finally:
            if self.rack.child_at(position) is None:
                child._set_location(previous)
        return child.id

    def remove(self, position: str) -> str:
        child = self.rack.child_at(position)
        if child is None:
            raise DeviceFault("CarrierMissing", "Rack seat is empty")
        self.check_unload(position, CarrierDescriptor.from_carrier(child))
        # 建场回滚时索引可能已占位，世界尚未接收该对象。此时须交还自由载具。
        destination = UNREGISTERED_LOCATION
        if child.id in self._world.carriers and self._world.has_carrier(child.id):
            destination = self._world.carrier_location(child.id)
        return self.rack.unload_from_rack(position, destination=destination).id


def mount_rack(world: LabWorld, rack: RackCarrier, seats: Mapping[str, Carrier]) -> RackHost:
    """建场时在外层事务之外调用一次。整架和单件后续均走 world.move_carrier_timed。"""
    validate_mount(world, rack, seats)
    host = RackHost(world, rack, seats)
    # 世界事务恢复槽位与载具，不回退设备注册。先注册空宿主，失败时最后撤销。
    world.register_device(host.id, host)
    try:
        with world.transaction():
            for seat, child in host._originals.items():
                host._registering = child
                world.register_carrier(child, (host.id, seat))
                if rack.child_at(seat) is not child:
                    raise RuntimeError("Rack did not confirm insert placement")
    except BaseException:
        world.unregister_device(host.id)
        raise
    finally:
        host._registering = None
    return host
