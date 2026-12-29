"""One native LabWorld session per EvalKit trial or training episode.

The trial owns the journal, budget and retry keys. World actions remain tentative
until the trial accepts their cost and wall time. Never expose the host snapshot.
"""

from copy import deepcopy

from labdojo.cli.fingerprint import cli_evaluation_version
from labdojo.cli.session import DEFAULT_SCENARIO, Session
from labdojo.cli.session_build import _json_safe_value
from labdojo.cli.units import to_seconds
from labdojo.evalkit.task import digest

from . import named_commands, transport
from .actions import command_tokens


def _snapshot(session, *, sealed=False):
    world = session.world
    report = world.conservation_report()
    names = named_commands.log_names(session)
    carriers = world.carrier_ids()
    ports = {}
    for carrier in carriers:
        owner, slot = world.carrier_location(carrier)
        ports[carrier] = [names.public(owner), slot] if slot is None else names.public(f"{owner}.{slot}").split(".", 1)
    return {
        "time_us": world.time_us,
        "sealed": sealed,
        "carrier_ports": ports,
        "material_conserved": report["all_conserved"],
        "material_sha256": digest(_json_safe_value([{c: world.carriers[c].truth() for c in carriers}, report])),
    }


class WorldRuntime:
    """Offer the registered empty-plate task a restricted view of the installed lab."""

    def __init__(self, *, seed, parameters, limits, trial_id):
        self._trial_id = trial_id
        self._data = transport.default_scenario(DEFAULT_SCENARIO)
        self._data["hidden"]["seed"] = seed
        self._data["hidden"]["carriers"]["P1"].pop("wells", None)
        self._data["public"]["budget"] = {k: limits[k] for k in ("time_s", "actions", "reads", "moves")}
        self._history = []
        self._pending = None
        self._open()
        manifest = self.session.unified_session.host_input_manifest
        self.identity = {k: manifest[k] for k in ("layout_id", "layout_sha256", "scenario_sha256")}
        self.identity["runtime_sha256"] = cli_evaluation_version()
        self.state = _snapshot(self.session)

    def _open(self):
        self.session = Session(deepcopy(self._data), session_id=self._trial_id)

    def _execute(self, tokens, remaining):
        session = self.session
        before = session.world.time_us
        # Supply the remaining counters to the normal admission guards. Session meters
        # a single proposal here. Trial alone keeps the running totals and debits them.
        for k in session.limits:
            if k != "time_s":
                session.limits[k] = remaining[k]
        session.spent = dict.fromkeys(session.spent, 0)
        receipt = named_commands.execute(session, tokens, interface="cli").to_dict()
        cost = {k: v for k, v in session.spent.items() if k in session.limits and k != "time_s" and v}
        cost.setdefault("actions", 0)
        elapsed = session.world.time_us - before
        if elapsed:
            cost["time_s"] = to_seconds(elapsed)
        return receipt, cost

    def propose(self, key, action, remaining):
        if self._pending is not None or self.state["sealed"]:
            raise RuntimeError("a proposal is already pending or the trial is sealed")
        try:
            tokens = command_tokens(action)
        except ValueError as error:
            return {"ok": False, "error": "invalid_action", "message": str(error)}
        if remaining["time_s"] <= 0 and tokens[0] == "transfer":
            return {"ok": False, "error": "budget", "resource": "time_s"}
        self._pending = (tokens, remaining, None)
        receipt, cost = self._execute(tokens, remaining)
        if not receipt["ok"]:
            error = receipt["error"]
            if error.get("error_id") == "BudgetExhausted":
                return {"ok": False, "error": "budget", "resource": error["message"].split()[0]}
            if error.get("class") in ("InternalError", "InternalServerError"):
                raise RuntimeError("LabWorld command execution failed")
            if not any(cost.values()):
                return {"ok": False, "error": "rejected", "reason": error}
            observation = {"error": error}
        else:
            observation = receipt["result"]
        proposed = _snapshot(self.session)
        if not proposed["material_conserved"]:
            raise RuntimeError("conservation check failed")
        self._pending = (tokens, remaining, proposed)
        return proposed, observation, cost

    def commit(self):
        tokens, remaining, proposed = self._pending
        if proposed is None:
            raise RuntimeError("no successful LabWorld proposal")
        self._history.append((tokens, remaining))
        self.state, self._pending = proposed, None

    def discard(self):
        if self._pending is None:
            return
        # A wall timeout may arrive after dispatch. Restore the exact committed
        # prefix, including the session-bound catalogue cursors and device state.
        self._pending = None
        self.session.close()
        self._open()
        for tokens, remaining in self._history:
            self._execute(tokens, remaining)
        if self.state != _snapshot(self.session):
            raise RuntimeError("LabWorld rollback differs from committed state")

    def seal(self):
        if not self.state["sealed"]:
            self.session.close()
            self.state = _snapshot(self.session, sealed=True)
        return self.state

    def close(self):
        if self.session is not None:
            self.seal()
            self.session = None
