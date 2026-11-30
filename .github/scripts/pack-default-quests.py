#!/usr/bin/env python3
import argparse
import base64
import gzip
import json
import math
import struct
import tempfile
from pathlib import Path

INT_RANGES = {
    1: (-128, 127),
    2: (-32768, 32767),
    3: (-(2**31), 2**31 - 1),
    4: (-(2**63), 2**63 - 1),
}


def reject_duplicate_json_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON member {key!r}")
        result[key] = value
    return result


def parse_byte_suffix(key):
    if ":" in key:
        prefix, suffix = key.rsplit(":", 1)
        try:
            tag_id = int(suffix)
            if -128 <= tag_id <= 127:
                return prefix, tag_id
        except ValueError:
            pass
    return key, 0


def fallback_tag_id(value):
    if isinstance(value, bool):
        return 1
    if type(value) is int:
        return 4
    if type(value) is float:
        return 6
    if isinstance(value, str):
        return 8
    if isinstance(value, list):
        return 9
    if isinstance(value, dict):
        return 10
    raise ValueError(f"unexpected JSON value {value!r}")


def validate_int(value, tag_id, path):
    if isinstance(value, bool):
        raise ValueError(f"{path}: expected an integer for NBT type {tag_id}, got bool")
    if type(value) is float:
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"{path}: expected an integer for NBT type {tag_id}, got {value!r}")
        value = int(value)
    elif type(value) is not int:
        raise ValueError(f"{path}: expected an integer for NBT type {tag_id}, got {type(value).__name__}")
    low, high = INT_RANGES[tag_id]
    if not (low <= value <= high):
        raise ValueError(f"{path}: value {value} is outside the range of NBT type {tag_id}")


def validate_float(value, tag_id, path):
    if isinstance(value, bool) or type(value) not in (int, float):
        raise ValueError(f"{path}: expected a number for NBT type {tag_id}, got {type(value).__name__}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{path}: expected a finite number for NBT type {tag_id}")
    if tag_id == 5:
        try:
            if not math.isfinite(struct.unpack(">f", struct.pack(">f", number))[0]):
                raise ValueError(f"{path}: value {value} overflows 32-bit float")
        except OverflowError as error:
            raise ValueError(f"{path}: value {value} overflows 32-bit float") from error


def validate_element(value, declared_id, path):
    if value is None:
        raise ValueError(f"{path}: unexpected null value")
    tag_id = fallback_tag_id(value) if declared_id <= 0 else declared_id
    if tag_id == 1 and (declared_id <= 0 or isinstance(value, bool)):
        if not isinstance(value, bool):
            raise ValueError(f"{path}: expected a boolean for NBT type 1")
        return 1
    if tag_id in INT_RANGES:
        validate_int(value, tag_id, path)
        return tag_id
    if tag_id in (5, 6):
        validate_float(value, tag_id, path)
        return tag_id
    if tag_id == 8:
        if not isinstance(value, str):
            raise ValueError(f"{path}: expected a string for NBT type 8, got {type(value).__name__}")
        return 8
    if tag_id == 10:
        if not isinstance(value, dict):
            raise ValueError(f"{path}: expected an object for NBT type 10, got {type(value).__name__}")
        validate_compound(value, path)
        return 10
    if tag_id == 7:
        if not isinstance(value, list):
            raise ValueError(f"{path}: expected a byte array for NBT type 7, got {type(value).__name__}")
        for index, item in enumerate(value):
            validate_element(item, 1, f"{path}[{index}]")
        return 7
    if tag_id == 11:
        if not isinstance(value, list):
            raise ValueError(f"{path}: expected an int array for NBT type 11, got {type(value).__name__}")
        for index, item in enumerate(value):
            validate_element(item, 3, f"{path}[{index}]")
        return 11
    if tag_id == 9:
        element_type = None
        if isinstance(value, list):
            for index, item in enumerate(value):
                resolved = validate_element(item, 0, f"{path}[{index}]")
                if element_type is None:
                    element_type = resolved
                elif element_type != resolved:
                    raise ValueError(f"{path}[{index}]: mixed NBT list element types ({element_type} vs {resolved})")
        elif isinstance(value, dict):
            for key, item in value.items():
                _, item_id = parse_byte_suffix(key)
                resolved = validate_element(item, item_id, f"{path}[{key}]")
                if element_type is None:
                    element_type = resolved
                elif element_type != resolved:
                    raise ValueError(f"{path}[{key}]: mixed NBT list element types ({element_type} vs {resolved})")
        else:
            raise ValueError(f"{path}: expected a list for NBT type 9, got {type(value).__name__}")
        return 9
    raise ValueError(f"{path}: unknown NBT type {tag_id}")


def validate_compound(compound, path):
    seen = set()
    for key, value in compound.items():
        nbt_key, tag_id = parse_byte_suffix(key)
        if nbt_key in seen:
            raise ValueError(f"{path}.{key}: duplicate NBT key {nbt_key!r}")
        seen.add(nbt_key)
        validate_element(value, tag_id, f"{path}.{key}")


def read_compound(path):
    text = path.read_text(encoding="utf-8").strip()
    try:
        compound = json.loads(
            text,
            parse_constant=reject_nonfinite,
            object_pairs_hook=reject_duplicate_json_keys,
        )
    except ValueError as error:
        raise ValueError(f"{path}: invalid JSON: {error}") from error
    if not isinstance(compound, dict):
        raise ValueError(f"{path}: expected a JSON object")
    try:
        validate_compound(compound, "$")
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from error
    return text, compound


def reject_nonfinite(value):
    raise ValueError(f"unexpected number {value}")


def read_id(compound, prefix, path):
    parts = []
    for suffix in ("High:4", "Low:4"):
        field = f"{prefix}{suffix}"
        if field not in compound:
            raise ValueError(f"{path}: missing {field}, expected a signed 64-bit integer")
        value = compound[field]
        if type(value) is not int or not -(2**63) <= value < 2**63:
            raise ValueError(f"{path}: invalid {field} value {value!r}, expected a signed 64-bit integer")
        parts.append(value)
    return tuple(parts)


def add_unique(records, record_id, record, path):
    if record_id in records:
        raise ValueError(f"{path}: duplicate ID {record_id}")
    records[record_id] = record


def compound_list(records):
    return "{" + ",".join(f'"{index}:10":{record}' for index, record in enumerate(records)) + "}"


def read_chapter_order(path):
    order = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        encoded = line.split(":", 1)[0]
        try:
            padded = encoded + "=" * (-len(encoded) % 4)
            quest_line_id = base64.b64decode(padded, altchars=b"-_", validate=True)
            if base64.urlsafe_b64encode(quest_line_id).decode() != padded:
                raise ValueError("expected a URL-safe UUID")
            order.append(struct.unpack(">qq", quest_line_id))
        except (ValueError, struct.error) as error:
            raise ValueError(f"{path}:{line_number}: invalid chapter ID") from error
    return order


def build_payload(source):
    settings_file = source / "QuestSettings.json"
    settings_text, settings = read_compound(settings_file)
    format_version = settings.get("format:8")
    if not isinstance(settings.get("betterquesting:10"), dict) or not isinstance(format_version, str):
        raise ValueError(f"{settings_file}: missing quest settings or format")

    quest_directory = source / "Quests"
    if not quest_directory.is_dir():
        raise ValueError(f"{quest_directory}: missing quest directory")
    quests = {}
    for quest_file in sorted(quest_directory.rglob("*.json"), key=Path.as_posix):
        text, quest = read_compound(quest_file)
        add_unique(quests, read_id(quest, "questID", quest_file), text, quest_file)

    chapters = {}
    for directory in sorted((source / "QuestLines").iterdir(), key=Path.as_posix):
        if not directory.is_dir():
            continue
        header_file = directory / "QuestLine.json"
        header_text, header = read_compound(header_file)
        if "quests:9" in header or "order:3" in header:
            raise ValueError(f"{header_file}: expected a split chapter header")
        entries = {}
        for entry_file in sorted(directory.glob("*.json"), key=Path.as_posix):
            if entry_file == header_file:
                continue
            text, entry = read_compound(entry_file)
            quest_id = read_id(entry, "questID", entry_file)
            if quest_id not in quests:
                raise ValueError(f"{entry_file}: chapter entry refers to missing quest {quest_id}")
            add_unique(entries, quest_id, text, entry_file)
        add_unique(
            chapters,
            read_id(header, "questLineID", header_file),
            (header_text, entries),
            header_file,
        )

    order_file = source / "QuestLinesOrder.txt"
    order = read_chapter_order(order_file)
    if len(order) != len(chapters) or set(order) != set(chapters):
        raise ValueError(f"{order_file}: order must list each chapter exactly once")

    # Embed the validated source objects without rounding any NBT number literals
    ordered_chapters = []
    for index, chapter_id in enumerate(order):
        header_text, entries = chapters[chapter_id]
        ordered_chapters.append(
            f'{header_text[:-1].rstrip()},"quests:9":{compound_list(entries.values())},"order:3":{index}}}'
        )
    return (
        f'{{"questSettings:10":{settings_text},"questDatabase:9":{compound_list(quests.values())},'
        f'"questLines:9":{compound_list(ordered_chapters)},"format:8":{json.dumps(format_version)}}}\n'
    )


def write_gzip(target, payload):
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        temporary = Path(directory) / target.name
        with temporary.open("wb") as stream:
            with gzip.GzipFile(filename="", mode="wb", compresslevel=6, fileobj=stream, mtime=0) as archive:
                archive.write(payload.encode("utf-8"))
        temporary.replace(target)


def main():
    parser = argparse.ArgumentParser(description="Pack split BetterQuesting defaults into one gzipped JSON file.")
    parser.add_argument("source", type=Path, help="split DefaultQuests directory")
    parser.add_argument("target", type=Path, help="DefaultQuests.json.gz output")
    args = parser.parse_args()
    try:
        write_gzip(args.target, build_payload(args.source))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
