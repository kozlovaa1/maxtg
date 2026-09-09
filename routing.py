from typing import Any


def strip_tg_chat_map_comments(raw_value: str) -> str:
    return "\n".join(line.split("#", 1)[0] for line in raw_value.splitlines())


def parse_max_chat_ids(raw_value: str | None) -> tuple[list[int], list[dict[str, Any]]]:
    chat_ids: list[int] = []
    warnings: list[dict[str, Any]] = []

    if not raw_value or raw_value.strip() == "":
        return chat_ids, warnings

    raw_value = strip_tg_chat_map_comments(raw_value)
    if raw_value.strip() == "":
        return chat_ids, warnings

    seen: set[int] = set()
    for position, raw_entry in enumerate(raw_value.split(","), start=1):
        entry = raw_entry.strip()
        if not entry:
            warnings.append({"position": position, "reason": "empty_entry"})
            continue

        try:
            chat_id = int(entry)
        except ValueError:
            warnings.append({"position": position, "reason": "invalid_max_chat_id"})
            continue

        if chat_id in seen:
            warnings.append({"position": position, "reason": "duplicate_max_chat_id"})
            continue

        seen.add(chat_id)
        chat_ids.append(chat_id)

    return chat_ids, warnings


def parse_tg_chat_map(raw_value: str | None) -> tuple[dict[int, str], list[dict[str, Any]]]:
    route_map: dict[int, str] = {}
    warnings: list[dict[str, Any]] = []

    if not raw_value or raw_value.strip() == "":
        return route_map, warnings

    raw_value = strip_tg_chat_map_comments(raw_value)
    if raw_value.strip() == "":
        return route_map, warnings

    for position, raw_entry in enumerate(raw_value.split(","), start=1):
        entry = raw_entry.strip()
        if not entry:
            warnings.append({"position": position, "reason": "empty_entry"})
            continue

        if ":" not in entry:
            warnings.append({"position": position, "reason": "missing_separator"})
            continue

        max_chat_id_raw, tg_chat_id_raw = entry.split(":", 1)
        max_chat_id_raw = max_chat_id_raw.strip()
        tg_chat_id = tg_chat_id_raw.strip()

        if not max_chat_id_raw:
            warnings.append({"position": position, "reason": "missing_max_chat_id"})
            continue

        try:
            max_chat_id = int(max_chat_id_raw)
        except ValueError:
            warnings.append({"position": position, "reason": "invalid_max_chat_id"})
            continue

        if not tg_chat_id:
            warnings.append({"position": position, "reason": "missing_tg_chat_id"})
            continue

        if max_chat_id in route_map:
            warnings.append({"position": position, "reason": "duplicate_max_chat_id"})

        route_map[max_chat_id] = tg_chat_id

    return route_map, warnings


def telegram_target_for(
    max_chat_id: int,
    route_map: dict[int, str],
    fallback_chat_id: str | None,
) -> tuple[str | None, str]:
    if max_chat_id in route_map:
        return route_map[max_chat_id], "mapped"

    if fallback_chat_id and fallback_chat_id.strip():
        return fallback_chat_id.strip(), "fallback_TG_CHAT_ID"

    return None, "missing_target"


def telegram_create_target_for(
    max_chat_id: int,
    chat_type: str | None,
    route_map: dict[int, str],
    tracked_max_chat_ids: set[int],
    fallback_chat_id: str | None,
    private_chat_id: str | None,
) -> tuple[str | None, str]:
    if max_chat_id in route_map:
        return route_map[max_chat_id], "mapped"

    normalized_chat_type = chat_type.strip().upper() if isinstance(chat_type, str) else "UNKNOWN"
    if normalized_chat_type == "DIALOG" and private_chat_id and private_chat_id.strip():
        return private_chat_id.strip(), "private_dialog"

    if max_chat_id in tracked_max_chat_ids:
        target, route = telegram_target_for(max_chat_id, {}, fallback_chat_id)
        if target is None:
            return None, "ignored_no_TG_TARGET"
        return target, route

    if normalized_chat_type == "UNKNOWN":
        return None, "ignored_unknown_chat_type"
    return None, "ignored_not_tracked"
