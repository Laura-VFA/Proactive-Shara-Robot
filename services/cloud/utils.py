import json
import logging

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
