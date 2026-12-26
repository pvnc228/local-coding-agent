"""Mask credential-like values before they reach models or persisted exports.

Known ceiling: attribute assignments such as ``self.token = "secret"`` and
``config.password = "hunter2"`` are intentionally left untouched to keep
SEARCH/REPLACE code context exact; short hardcoded secrets without a known
token prefix may also pass through.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
import re
from typing import Any

REDACTED = "[REDACTED]"
PRIVATE_KEY_MASK = "[REDACTED PRIVATE KEY]"
_MASKS = {REDACTED, PRIVATE_KEY_MASK}
# shortcut: nesting deeper than 64 masks the whole subtree (ceiling).
_MAX_DEPTH = 64
# shortcut: patch-like result fields stay raw for Apply/handoff; persisted
# results keep only top-level patch/edits raw (see redact_persisted_result).
_CHAIN_PRESERVE_KEYS = frozenset({"patch", "edits", "last_patch", "resolved_patch"})

_SENSITIVE_WORD_RE = re.compile(
    r"(?i)(?<![a-z])(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|"
    r"private[_-]?key|client[_-]?secret|auth[_-]?key|credential)(?![a-z])"
)
_META_KEY_RE = re.compile(
    r"(?i)(?:^|[_-])(?:max|min|num|total|count|len|size|limit|budget|hash|type|path)(?:$|[_-])"
)
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?"
    r"(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)"
)
_AUTH_HEADER_RE = re.compile(r"(?im)^([ \t]*(?:proxy-)?authorization[ \t]*:[ \t]*)([^\r\n]+)")
_BEARER_RE = re.compile(r"(?i)\b(bearer\s+)(?!\[REDACTED\])[^\s,;\"']+")
_ASSIGNMENT_RE = re.compile(
    r"(?m)(?P<key>[\"']?[A-Za-z_][A-Za-z0-9_.-]*[\"']?)"
    r"(?P<sep>[ \t]*(?P<op>(?<![=!<>])=(?!=)|:(?!:))[ \t]*)"
    r"(?P<value>\"(?:[^\"\\\r\n]|\\.)*\"|'(?:[^'\\\r\n]|\\.)*'|[^\s,;#()\[\]{}]+)"
)
_URL_CREDENTIAL_RE = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://[^/\s:@]+:)([^/\s@]+)(@)")
_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|"
    r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})"
)
_TYPE_NAMES = {
    "str", "int", "bool", "float", "bytes", "bytearray", "list", "dict",
    "tuple", "set", "frozenset", "object", "none", "null", "any", "optional",
    "sequence", "mapping", "iterable", "callable", "union", "literal", "path",
    "datetime", "date", "decimal", "number",
}


def is_sensitive_key(key: str) -> bool:
    if not isinstance(key, str):
        return False
    cleaned = key.strip().strip("\"'")
    if not _SENSITIVE_WORD_RE.search(cleaned) or _META_KEY_RE.search(cleaned):
        return False
    return True


def _is_masked(value: str) -> bool:
    stripped = value.strip()
    if stripped in _MASKS:
        return True
    return bool(re.fullmatch(r"(?i)bearer\s+\[REDACTED\]", stripped))


def _mask_value(value: str) -> str:
    if value[:1] in {'"', "'"} and value[-1:] == value[:1] and len(value) >= 2:
        inner = value[1:-1]
        if inner in _MASKS:
            return value
        return f"{value[0]}{REDACTED}{value[-1]}"
    if value in _MASKS:
        return value
    return REDACTED


def _is_empty_value(value: str) -> bool:
    stripped = value.strip()
    if stripped in {"", "None", "null", "~"} or _is_masked(stripped):
        return True
    if len(stripped) >= 2 and stripped[0] in {'"', "'"} and stripped[-1] == stripped[0]:
        inner = stripped[1:-1]
        return inner.strip() == "" or inner in _MASKS
    return False


def _looks_like_type(value: str) -> bool:
    base = re.split(r"[\[\(|,\s]", value.strip(), maxsplit=1)[0].rstrip(")]")
    return base.casefold() in _TYPE_NAMES


def _mask_sensitive_mapping_value(item: Any) -> tuple[Any, int]:
    if item is None or item == "" or (isinstance(item, str) and item in _MASKS):
        return item, 0
    if isinstance(item, str) and item.startswith("-----BEGIN"):
        return PRIVATE_KEY_MASK, 1
    return REDACTED, 1


def redact_text(text: str) -> tuple[str, int]:
    """Return masked text and the number of hidden values."""
    if not isinstance(text, str) or not text:
        return text, 0
    count = 0

    def sub_private(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return PRIVATE_KEY_MASK

    text = _PRIVATE_KEY_RE.sub(sub_private, text)

    def sub_url(match: re.Match[str]) -> str:
        nonlocal count
        if match.group(2) in _MASKS:
            return match.group(0)
        count += 1
        return match.group(1) + REDACTED + match.group(3)

    text = _URL_CREDENTIAL_RE.sub(sub_url, text)

    for name, value in os.environ.items():
        if is_sensitive_key(name) and len(value) >= 6 and value not in _MASKS:
            occurrences = text.count(value)
            if occurrences:
                text = text.replace(value, REDACTED)
                count += occurrences

    def sub_auth(match: re.Match[str]) -> str:
        nonlocal count
        if _is_masked(match.group(2)):
            return match.group(0)
        count += 1
        return match.group(1) + REDACTED

    text = _AUTH_HEADER_RE.sub(sub_auth, text)

    def sub_bearer(match: re.Match[str]) -> str:
        nonlocal count
        if match.group(0).split(None, 1)[-1] in _MASKS:
            return match.group(0)
        count += 1
        return match.group(1) + REDACTED

    text = _BEARER_RE.sub(sub_bearer, text)

    def sub_assignment(match: re.Match[str]) -> str:
        nonlocal count
        text_value = match.string
        if match.start() > 0 and text_value[match.start() - 1] == ".":
            return match.group(0)
        key = match.group("key").strip("\"'")
        if "." in key or not is_sensitive_key(key):
            return match.group(0)
        value = match.group("value")
        if _is_empty_value(value):
            return match.group(0)
        index = match.end()
        while index < len(text_value) and text_value[index] in " \t":
            index += 1
        if index < len(text_value) and text_value[index] in "([{":
            return match.group(0)
        if (
            match.group("op") == ":"
            and value[:1] not in {'"', "'"}
            and _looks_like_type(value)
        ):
            return match.group(0)
        masked = _mask_value(value)
        if masked == value:
            return match.group(0)
        count += 1
        return match.group("key") + match.group("sep") + masked

    text = _ASSIGNMENT_RE.sub(sub_assignment, text)

    def sub_token(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return REDACTED

    text = _TOKEN_RE.sub(sub_token, text)
    return text, count


def redact_data(
    value: Any,
    *,
    preserve_keys: frozenset[str] = frozenset(),
    depth: int = 0,
) -> tuple[Any, int]:
    """Recursively mask secrets in strings and sensitive mapping values."""
    if depth > _MAX_DEPTH:
        if isinstance(value, (str, bytes, Mapping, list, tuple)):
            return REDACTED, 1
        return value, 0
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        result: dict[Any, Any] = {}
        total = 0
        for key, item in value.items():
            if key in preserve_keys:
                result[key] = item
                continue
            redacted_key, key_count = redact_text(key) if isinstance(key, str) else (key, 0)
            total += key_count
            if is_sensitive_key(key):
                masked, mask_count = _mask_sensitive_mapping_value(item)
                result[redacted_key] = masked
                total += mask_count
            else:
                redacted_item, item_count = redact_data(
                    item, preserve_keys=preserve_keys, depth=depth + 1
                )
                result[redacted_key] = redacted_item
                total += item_count
        return result, total
    if isinstance(value, tuple):
        items = []
        total = 0
        for item in value:
            redacted_item, item_count = redact_data(
                item, preserve_keys=preserve_keys, depth=depth + 1
            )
            items.append(redacted_item)
            total += item_count
        return tuple(items), total
    if isinstance(value, list):
        items = []
        total = 0
        for item in value:
            redacted_item, item_count = redact_data(
                item, preserve_keys=preserve_keys, depth=depth + 1
            )
            items.append(redacted_item)
            total += item_count
        return items, total
    return value, 0


def redact_json_text(
    text: str, *, preserve_keys: frozenset[str] = frozenset()
) -> tuple[str, int]:
    """Redact a JSON payload structurally when possible, else as plain text."""
    if not isinstance(text, str) or not text:
        return text, 0
    stripped = text.lstrip()
    if stripped[:1] in "[{":
        try:
            parsed = json.loads(text)
        except RecursionError:
            return REDACTED, 1
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            redacted, count = redact_data(parsed, preserve_keys=preserve_keys)
            if not count:
                return text, 0
            return json.dumps(redacted, ensure_ascii=False, separators=(",", ":")), count
    return redact_text(text)


def _redact_result_value(value: Any, depth: int = 0) -> tuple[Any, int]:
    if depth > _MAX_DEPTH:
        if isinstance(value, (str, bytes, Mapping, list, tuple)):
            return REDACTED, 1
        return value, 0
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        result: dict[Any, Any] = {}
        total = 0
        for key, item in value.items():
            if key in _CHAIN_PRESERVE_KEYS:
                result[key] = item
                continue
            redacted_key, key_count = redact_text(key) if isinstance(key, str) else (key, 0)
            total += key_count
            if is_sensitive_key(key):
                masked, mask_count = _mask_sensitive_mapping_value(item)
                result[redacted_key] = masked
                total += mask_count
            else:
                redacted_item, item_count = _redact_result_value(item, depth + 1)
                result[redacted_key] = redacted_item
                total += item_count
        return result, total
    if isinstance(value, tuple):
        items = []
        total = 0
        for item in value:
            redacted_item, item_count = _redact_result_value(item, depth + 1)
            items.append(redacted_item)
            total += item_count
        return tuple(items), total
    if isinstance(value, list):
        items = []
        total = 0
        for item in value:
            redacted_item, item_count = _redact_result_value(item, depth + 1)
            items.append(redacted_item)
            total += item_count
        return items, total
    return value, 0


def redact_result(value: Any) -> tuple[Any, int]:
    """Redact a result while keeping patch-like fields usable for apply/handoff."""
    return _redact_result_value(value)


def redact_persisted_result(value: Any) -> tuple[Any, int]:
    """Redact a cached result; keep top-level patch/edits raw only if accepted."""
    if not isinstance(value, Mapping):
        return redact_data(value)
    accepted = value.get("status") == "accepted"
    result: dict[Any, Any] = {}
    total = 0
    for key, item in value.items():
        if accepted and key in {"patch", "edits"}:
            result[key] = item
            continue
        redacted_item, item_count = redact_data(item)
        result[key] = redacted_item
        total += item_count
    return result, total
