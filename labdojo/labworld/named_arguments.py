"""Resolve only command positions which refer to hardware, ports or job handles."""

import json
import shlex

_TARGETS = {"call", "read", "describe", "set", "recover", "wait", "status", "cancel", "result"}
# These are address arguments. A carrier, well, sample, value or answer is not an address.
ADDRESSES = frozenset((
    "to", "from", "slot", "port", "mover", "arm", "dock", "device", "park_port", "target_slot",
))


def _object(pairs):
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError("duplicate key")
    return obj


def _arguments(text, resolve):
    # Never turn invalid JSON into a valid request by dropping duplicates or
    # non-finite values. Leave diagnostics to the original command parser.
    try:
        fields = json.loads(text, object_pairs_hook=_object)
        if not isinstance(fields, dict):
            return text
        json.dumps(fields, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError):
        return text
    mapped = {k: resolve(v) if k in ADDRESSES and isinstance(v, str) else v for k, v in fields.items()}
    return text if mapped == fields else json.dumps(mapped, ensure_ascii=False, separators=(",", ":"))


def _batch(text, resolve):
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            tokens = shlex.split(line)
        except ValueError:
            return text
        # The native batch grammar permits an optional "lab" prefix. It
        # rejects nested batch and submit itself. Never open any files here.
        j = int(tokens[:1] == ["lab"])
        translated = translate(tokens[j:], resolve, nested=True)
        if translated != tokens[j:]:
            lines[i] = shlex.join(tokens[:j] + translated) + ("\n" if line.endswith("\n") else "")
    return "".join(lines)


def translate(tokens, resolve, *, nested=False):
    """Retain global flags and their literal values, including request IDs."""
    if not isinstance(tokens, list) or not all(isinstance(v, str) for v in tokens):
        return tokens
    result = tokens.copy()
    positions = []
    i = 0
    while i < len(tokens):
        flag = tokens[i]
        if flag == "--request-id":
            i += 2
        elif flag in ("--dry-run", "--json"):
            i += 1
        else:
            positions.append(i)
            if flag in ("--text", "--args", "--answer") and i + 1 < len(tokens):
                positions.append(i + 1)
                i += 1
            i += 1
    if not positions:
        return result
    cmd = tokens[positions[0]]
    if cmd == "instrument" and len(positions) > 1 and tokens[positions[1]] == "describe":
        cmd, positions = "describe", positions[1:]
    if cmd in _TARGETS and len(positions) > 1:
        target = positions[1]
        result[target] = resolve(tokens[target])
    is_path = cmd == "lab" and len(positions) > 1 and tokens[positions[1]] == "path"
    if cmd not in ("call", "transfer", "batch") and not is_path:
        return result
    for j, index in enumerate(positions):
        flag, sep, value = tokens[index].partition("=")
        if not flag.startswith("--"):
            continue
        key = flag[2:].replace("-", "_")
        if not sep:
            if j + 1 >= len(positions):
                continue
            index = positions[j + 1]
            value = tokens[index]
        if cmd == "batch" and key == "text" and not nested:
            translated = _batch(value, resolve)
        elif cmd == "call" and key == "args":
            translated = _arguments(value, resolve)
        elif (cmd == "call" and key in ADDRESSES) or ((cmd == "transfer" or is_path) and key == "to"):
            translated = resolve(value)
        else:
            continue
        result[index] = flag + sep + translated if sep else translated
    return result
