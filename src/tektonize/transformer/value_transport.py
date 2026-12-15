"""JSON transport for concrete factory inputs, preserving shared list/map identity."""

from __future__ import annotations

from typing import Any


def encode_values(value: Any) -> dict[str, Any]:
    objects: list[dict[str, Any]] = []
    indices: dict[int, int] = {}

    def encode(item: Any) -> Any:
        if isinstance(item, (dict, list)):
            identity = id(item)
            if identity not in indices:
                indices[identity] = len(objects)
                record: dict[str, Any] = {"kind": "map" if isinstance(item, dict) else "list"}
                objects.append(record)
                record["items"] = (
                    [[encode(k), encode(v)] for k, v in item.items()]
                    if isinstance(item, dict)
                    else [encode(v) for v in item]
                )
            return {"ref": indices[identity]}
        if item is not None and type(item) not in (str, bool, int, float):
            raise ValueError("Task data inputs must be scalar, list or map values")
        return {"value": item}

    root = encode(value)
    return {"root": root, "objects": objects}


def decode_values(encoded: dict[str, Any]) -> Any:
    """Embedded in Tasks; no imports from the converter are required."""
    objects: list[Any] = [{} if node["kind"] == "map" else [] for node in encoded["objects"]]

    def decode(node: dict[str, Any]) -> Any:
        return objects[node["ref"]] if "ref" in node else node["value"]

    for target, node in zip(objects, encoded["objects"], strict=True):
        if node["kind"] == "map":
            target.update((decode(key), decode(value)) for key, value in node["items"])
        else:
            target.extend(decode(value) for value in node["items"])
    return decode(encoded["root"])
