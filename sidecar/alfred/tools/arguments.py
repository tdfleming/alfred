"""Checking a model's tool arguments against the tool's declared parameters."""

from __future__ import annotations

import json
from typing import Any

_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "object": (dict,),
    "null": (type(None),),
}


def check_arguments(
    schema: dict[str, Any], args: dict[str, Any], *, allow_unknown: bool = False
) -> tuple[dict[str, Any], list[str]]:
    """Return the arguments with harmless mistakes corrected, and any problems left.

    Only common schema features are checked. Anything else is left to the tool itself.
    """
    problems: list[str] = []
    fixed = _check_object(schema, args, "", problems, allow_unknown)
    return fixed, problems


def _check_object(
    schema: dict[str, Any],
    value: dict[str, Any],
    path: str,
    problems: list[str],
    allow_unknown: bool,
) -> dict[str, Any]:
    properties = schema.get("properties")
    properties = properties if isinstance(properties, dict) else {}
    required = schema.get("required")
    required = required if isinstance(required, list) else []
    fixed: dict[str, Any] = {}
    for name, item in value.items():
        spec = properties.get(name)
        if isinstance(spec, dict):
            if item is None and name not in required and not _accepts(spec, None):
                continue  # Models often send null for "not given".
            fixed[name] = _check_value(spec, item, f"{path}{name}", problems)
        elif schema.get("additionalProperties") is False or not allow_unknown:
            known = ", ".join(properties) or "none"
            problems.append(f"'{path}{name}' is not an argument (available: {known})")
        else:
            fixed[name] = item
    problems.extend(f"'{path}{name}' is required" for name in required if name not in value)
    return fixed


def _check_value(spec: dict[str, Any], value: Any, path: str, problems: list[str]) -> Any:
    if not _accepts(spec, value):
        value = _convert(spec, value)
        if not _accepts(spec, value):
            expected = " or ".join(_type_names(spec))
            problems.append(f"'{path}' must be {expected}")
            return value
    choices = spec.get("enum")
    if isinstance(choices, list) and value not in choices:
        matches = [c for c in choices if isinstance(c, str) and c.lower() == str(value).lower()]
        if len(matches) != 1:
            problems.append(f"'{path}' must be one of: {', '.join(map(str, choices))}")
            return value
        value = matches[0]
    if isinstance(value, dict) and isinstance(spec.get("properties"), dict):
        return _check_object(spec, value, f"{path}.", problems, allow_unknown=True)
    items = spec.get("items")
    if isinstance(value, list) and isinstance(items, dict):
        return [
            _check_value(items, item, f"{path}[{idx}]", problems) for idx, item in enumerate(value)
        ]
    return value


def _type_names(spec: dict[str, Any]) -> list[str]:
    declared = spec.get("type")
    names = declared if isinstance(declared, list) else [declared]
    return [name for name in names if isinstance(name, str)]


def _accepts(spec: dict[str, Any], value: Any) -> bool:
    names = _type_names(spec)
    if not names or any(name not in _TYPES for name in names):
        return True
    for name in names:
        # Python counts True as an integer.
        if isinstance(value, bool) and name != "boolean":
            continue
        if isinstance(value, _TYPES[name]):
            return True
    return False


def _convert(spec: dict[str, Any], value: Any) -> Any:
    """Convert a value whose meaning is clear despite its type, such as "5" for 5."""
    names = _type_names(spec)
    if isinstance(value, float) and "integer" in names and value.is_integer():
        return int(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and "string" in names:
        return str(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            parsed = json.loads(text.lower() if text.lower() in ("true", "false") else text)
        except ValueError:
            return value
        if isinstance(parsed, float) and "integer" in names and parsed.is_integer():
            parsed = int(parsed)
        if parsed is not None and _accepts(spec, parsed):
            return parsed
    return value
