"""User-facing identifiers over an unchanged native command and replay protocol."""

from labdojo.cli.core import Core
from labdojo.cli.receipt import EXIT_VALIDATION_ERROR, Receipt

from . import CONNECTED_LAYOUT_ID, FULL_LAYOUT_IDS
from .device_names import AmbiguousName, build_names
from .named_arguments import translate
from .named_fields import project
from .transport import NAMED_VERSION


def _vocabulary(session):
    # Derive names exclusively from the bound layout. Do not infer a device
    # from a short name, consult hidden fields or re-open a user path.
    world = getattr(session, "unified_session", None)
    if world is None:
        cell = session.workcell
        return build_names({"devices": cell.devices, "ports": cell.ports})
    if world.layout_id in FULL_LAYOUT_IDS and (
            world.layout_id != CONNECTED_LAYOUT_ID or session.task_version < NAMED_VERSION):
        return None
    devices = {key: {"asset": device.asset, "parameters": world.transport.get(key, {})}
               for key, device in world.device_capabilities.items()}
    return build_names({"devices": devices, "ports": dict.fromkeys(world.port_to_slot, {})})


def _book(session):
    if not hasattr(session, "command_names"):
        session.command_names = _vocabulary(session)
    return session.command_names


def log_names(session):
    """Named records from v5 onward must render identically after an isolated native replay."""
    world = getattr(session, "unified_session", None)
    if getattr(world, "layout_id", None) == CONNECTED_LAYOUT_ID and session.task_version >= NAMED_VERSION:
        return _book(session)
    return None


def _ambiguous(session, exc):
    choices = ", ".join(exc.options[:6])
    if len(exc.options) > 6:
        choices += ", ..."
    return Receipt({
        "time_s": session.time_s,
        "error": {"error_id": "AmbiguousName", "class": "ValidationError", "parameter": "device",
                  "message": f"Multiple matches. Specify one instance: {choices}",
                  "fix": "Use an exact name from list or lab stations.", "options": list(exc.options)},
        "side_effects": {}, "budget_delta": {},
    }, EXIT_VALIDATION_ERROR)


def execute(session, tokens, *, publish=None, **kwargs):
    """Use the same address book in the terminal, local SDK and named EvalKit trials.

    Translate at the boundary. Keep the underlying world, internal job IDs
    and the replay's original invocation unchanged.
    """
    with session.lock:
        names = _book(session)
        if names is None:
            return Core.execute(session, tokens, publish=publish, **kwargs)
        try:
            internal = translate(tokens, names.internal)
        except AmbiguousName as exc:
            receipt = _ambiguous(session, exc)
            if publish is not None:
                publish(receipt)
            return receipt

    def present(receipt):
        return Receipt(project(receipt.to_dict(), names), receipt.exit_code)

    def deliver(receipt):
        return publish(present(receipt))

    return present(Core.execute(session, internal, publish=deliver if publish else None, **kwargs))
