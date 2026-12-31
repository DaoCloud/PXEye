"""Compose two read-only Secret volumes in a memory-backed volume for health."""

import json
import os
import time
from pathlib import Path


def profiles(raw):
    def unique(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError
        return data

    data = json.loads(raw, object_pairs_hook=unique)
    if not isinstance(data, dict) or data.keys() != {"profiles"}:
        raise ValueError
    rows = data["profiles"]
    if not isinstance(rows, dict):
        raise ValueError
    for row in rows.values():
        if (
            not isinstance(row, dict)
            or row.keys() != {"username", "password"}
            or not all(isinstance(v, str) and v for v in row.values())
        ):
            raise ValueError
    return rows


def combine(original, managed, required):
    if original.keys() & managed.keys() or not set(required) <= original.keys():
        raise ValueError
    return json.dumps({"profiles": original | managed}, sort_keys=True).encode()


def main():
    target = Path("/merged/credentials.json")
    previous = None
    required = json.loads(os.environ["EXTERNAL_PROFILES"])
    while True:
        try:
            payload = combine(
                profiles(Path("/inputs/original.json").read_bytes()),
                profiles(Path("/inputs/managed.json").read_bytes()),
                required,
            )
            if payload != previous:
                temp = target.with_suffix(".tmp")
                temp.unlink(missing_ok=True)
                temp.write_bytes(payload)
                temp.chmod(0o444)
                temp.replace(target)
                previous = payload
        except (OSError, ValueError) as error:
            # Never log credentials. A bad rotation must not replace a usable snapshot.
            print("Cannot merge monitoring credentials:", type(error).__name__, flush=True)
            if previous is None:
                raise SystemExit(1) from None
        time.sleep(15)


if __name__ == "__main__":
    main()
