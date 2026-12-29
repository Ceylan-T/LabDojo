"""Two synthetic colour swatches in one native workstation. No separate training world."""

from functools import cache

from ..task import canonical

FIXTURE = "colour-swatches-v1"
DEFAULT_DEVICE = "opentrons_flex"
INSTRUCTIONS = {
    "instruction.md": 'On this deck, copy the colour from P1.A1 to P2.B1 and the blank from P1.A2 to P2.B2. '
                      'Aim for 5 uL in each target (4 to 6 accepted). Do not touch other wells. '
                      'Submit {"plate":"P2"}.\n',
    "instruction.zh.md": '在指定工作台上，将 P1.A1 的色样和 P1.A2 的空白分别放到 P2.B1 和 P2.B2。'
                         '每孔目标 5 µL，接受 4 至 6 µL。不得操作其他孔。提交 {"plate":"P2"}。\n',
}


@cache
def _stations():
    """Bind a public device ID to the same installed, versioned seats as the CLI."""
    from labdojo.cli.stations.simready_sbs_stations import LIQUID_HANDLER_R1_ASSETS
    from labdojo.labworld.connected import FLEX_STATIONS, expand_layout, installed, deck_entries
    from labdojo.labworld.device_names import build_names
    from labdojo.labworld.transport import DECK_VERSION
    config = installed()
    names = build_names(expand_layout(config, version=DECK_VERSION))
    return {names.public(name): ("transfer_liquid" if name in FLEX_STATIONS else "transfer_batch",
                                 deck_entries(config, name)[:2])
            for name in (*FLEX_STATIONS, *LIQUID_HANDLER_R1_ASSETS)}


def station(device):
    if isinstance(device, str) and device in _stations():
        return _stations()[device]
    raise ValueError("expected a named liquid workstation for swatches")


def decisions(device):
    """Consume the same public deck as an agent. No hidden state or scoring calls."""
    deck = (yield ["read", device, "deck"])["deck"]
    if {s["carrier"] for s in deck["slots"].values() if s["confirmed"] and s["carrier"]} != {"P1", "P2"}:
        raise ValueError("expected two confirmed swatch plates")
    pairs = [["P1", "A1", "P2", "B1", 5], ["P1", "A2", "P2", "B2", 5]]
    action, _ = station(device)
    if action == "transfer_batch":
        yield ["call", device, action, "--transfers", canonical(pairs)]
    else:
        for src, a, dst, b, volume in pairs:
            yield ["call", device, action, "--src-carrier", src, "--src-well", a,
                   "--dst-carrier", dst, "--dst-well", b, "--volume-ul", str(volume)]
    yield ["submit", "--answer", canonical({"plate": "P2"})]


def judge(world, journal, answer):
    """Check every affected well, then verify the final native state only after submission."""
    if type(answer) is not dict:
        return False, "no_submission"
    touched = set()
    for row in journal:
        result = row["receipt"].get("result") or {}
        if result.get("action") not in ("transfer_liquid", "transfer_batch") or result.get("status") != "completed":
            continue
        for pair in result.get("batch_receipt", {}).get("pairs", [result]):
            touched.add((*pair["source"], *pair["target"]))
    if not touched:
        return False, "missing_transfer"
    if touched != {("P1", "A1", "P2", "B1"), ("P1", "A2", "P2", "B2")}:
        return False, "wrong_wells"
    if answer != {"plate": "P2"}:
        return False, "wrong_claim"
    wells = world.get_carrier("P2").plate.wells
    if (not all(4 <= wells[w].volume_ul <= 6 for w in ("B1", "B2"))
            or wells["B1"].dye_nmol <= 0 or wells["B2"].dye_nmol != 0):
        return False, "wrong_swatches"
    return True, "verified"
