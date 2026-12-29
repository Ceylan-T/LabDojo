"""Map approved structured transport actions to the same arguments as the CLI."""

def _token(value):
    if (type(value) is not str or not 1 <= len(value) <= 1024 or not value.isprintable()
            or value.startswith("-") or any(c.isspace() or c == "," for c in value)):
        raise ValueError("expected one identifier")
    return value


def _catalog(action):
    cmd = action["command"]
    if not set(action) <= {"command", "kind", "action", "carrier", "available", "zone", "limit", "cursor"}:
        raise ValueError("unsupported filter")
    if cmd == "routes" and "kind" in action:
        raise ValueError("routes has no kind option")
    if type(action.get("available", False)) is not bool:
        raise ValueError("available must be boolean")
    tokens = ["lab", "routes"] if cmd == "routes" else ["list"]
    for key in ("kind", "action", "carrier", "zone", "cursor"):
        if key in action:
            tokens += ["--" + key, _token(action[key])]
    if "limit" in action:
        if type(action["limit"]) is not int or not 1 <= action["limit"] <= 100:
            raise ValueError("invalid page size")
        tokens.extend(["--limit", str(action["limit"])])
    if action.get("available"):
        tokens.append("--available")
    return tokens


def command_tokens(action):
    """Only observation and empty-carrier logistics are available in this exercise."""
    cmd = _token(action.get("command"))
    keys = action.keys() - {"command"}
    if cmd in ("list", "routes"):
        return _catalog(action)
    if cmd in ("path", "transfer") and keys == {"carrier", "to"}:
        carrier, target = _token(action["carrier"]), _token(action["to"])
        if cmd == "path":
            return ["lab", "path", "--carrier", carrier, "--to", target]
        return ["transfer", carrier, "--to", target]
    if cmd == "stations" and keys in (set(), {"carrier"}):
        return ["lab", "stations"] + (["--carrier", _token(action["carrier"])] if keys else [])
    if cmd in ("read", "describe") and keys == {"device"} and action["device"] != "world":
        return [cmd, _token(action["device"])]
    if cmd in ("time", "status") and not keys:
        return [cmd]
    raise ValueError("Unknown command or unexpected fields")
