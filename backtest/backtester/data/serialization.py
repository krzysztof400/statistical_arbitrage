"""Versioned canonical JSON values shared by caches and reports."""
from dataclasses import fields, is_dataclass
from decimal import Decimal
from fractions import Fraction
import hashlib
import json
from pathlib import Path
from collections.abc import Mapping


def value(obj):
    if is_dataclass(obj):
        return {f.name: value(getattr(obj, f.name)) for f in fields(obj)}
    if isinstance(obj, Fraction):
        return f"{obj.numerator}/{obj.denominator}"
    if isinstance(obj, (Decimal, Path)):
        return str(obj)
    if isinstance(obj, Mapping):
        return {str(k): value(v) for k, v in obj.items()}
    if isinstance(obj, (tuple, list)):
        return [value(v) for v in obj]
    return obj


def canonical(obj) -> bytes:
    return (json.dumps(value(obj), sort_keys=True, separators=(",", ":"),
                       ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
