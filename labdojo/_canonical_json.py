"""Canonical JSON encoding shared by receipts and actuator request identities."""

import json


def _normalize_zero(value):
    if type(value) is float and value == 0:
        return 0.0
    if isinstance(value, dict):
        return {key: _normalize_zero(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize_zero(item) for item in value]
    return value


def canonical_json(obj: object) -> str:
    """生成紧凑、键排序的 JSON，保留 Unicode 字符并拒绝非有限数。"""
    return json.dumps(_normalize_zero(obj), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
