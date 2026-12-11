import json
import logging
import os

logger = logging.getLogger('Utils')


def load_json(filename, default):
    data = default

    try:
        with open(filename, "r", encoding="utf-8") as file:
            data = json.load(file)
    except FileNotFoundError:
        logger.warning(f"File {filename} not found, using default value")
        data = default
    except json.JSONDecodeError as e:
        logger.error(f"File {filename} contains invalid JSON ({e}), using default value")
        data = default

    return data


def save_json(filename, data):
    with open(filename, "w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=4)


# JSON Lines: one JSON object per line, so new items are added at the end of the file without rewriting it
def _to_jsonl(items):
    return ''.join(json.dumps(item, ensure_ascii=False) + '\n' for item in items)


def load_jsonl(filename):
    ''' Items of a .jsonl file ([] if it does not exist). A damaged line (for example a write cut by a power failure) is skipped. '''
    items = []

    try:
        with open(filename, "r", encoding="utf-8") as file:
            for number, line in enumerate(file, 1):
                if line.strip():
                    try:
                        items.append(json.loads(line))
                    except json.JSONDecodeError:
                        logger.warning(f"Skipped damaged line {number} of {filename}")
    except FileNotFoundError:
        logger.warning(f"File {filename} not found, using default value")

    return items


def append_jsonl(filename, items):
    ''' Add the items at the end of the file (it is created if it does not exist). '''
    lines = _to_jsonl(items).encode("utf-8")  # Converted first, so an item that cannot be saved does not leave half a write
    os.makedirs(os.path.dirname(filename) or '.', exist_ok=True)

    if os.path.exists(filename) and os.path.getsize(filename) > 0:
        with open(filename, "rb") as file:
            file.seek(-1, os.SEEK_END)
            if file.read(1) != b'\n':  # The last write was cut: do not glue the new item to the damaged line
                lines = b'\n' + lines

    with open(filename, "ab") as file:
        file.write(lines)


def save_jsonl(filename, items):
    ''' Replace the whole file (written aside and then renamed, so it is never left half written). '''
    os.makedirs(os.path.dirname(filename) or '.', exist_ok=True)
    temp_filename = filename + '.tmp'

    with open(temp_filename, "w", encoding="utf-8") as file:
        file.write(_to_jsonl(items))
    os.replace(temp_filename, filename)
