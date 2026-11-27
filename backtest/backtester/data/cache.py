"""Content-addressed Parquet cache. Validation completes before publication.

Preprocessing has explicit input/event/line budgets and fails closed when exceeded;
cache replay uses bounded Arrow batches. No pickle or host paths in cache keys.
"""
from dataclasses import asdict
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import shutil
import tempfile

import pyarrow as pa
import pyarrow.parquet as pq

from .models import BookUpdate, NormalizedEvent, Ticker, Trade
from .quality import data_quality
from .reader import ReplayDiagnostics, checked_replay, iter_merged_events
from .serialization import canonical, sha256_file, value

PARSER_VERSION = "b04-d01-1"
CACHE_VERSION = 1
EVENT_SCHEMA = pa.schema([
    ("recv_ns", pa.int64()), ("time_ns", pa.int64()), ("kind", pa.string()),
    ("ordinal", pa.int64()), ("payload", pa.string()), ("time_source", pa.string()),
    ("session_order", pa.int64()), ("session_id", pa.string()),
    ("file_order", pa.int64()), ("line_no", pa.int64()), ("item_index", pa.int64()),
])


def encode_event(event):
    row = asdict(event)
    row["payload"] = canonical(event.payload).decode().strip()
    return row


def decode_event(row):
    payload = json.loads(row["payload"])
    if row["kind"] == "book":
        for side in ("bids", "asks"):
            payload[side] = tuple(tuple(level) for level in payload[side])
        payload = BookUpdate(**payload)
    elif row["kind"] == "trade":
        payload = Trade(**payload)
    elif row["kind"] == "ticker":
        for field in ("mark_price", "funding_rate"):
            if payload[field] is not None:
                payload[field] = Fraction(payload[field])
        payload = Ticker(**payload)
    return NormalizedEvent(**{**row, "payload": payload})


class NormalizedDataset:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.manifest = json.loads((self.directory / "manifest.json").read_bytes())
        if self.manifest["cache_version"] != CACHE_VERSION:
            raise ValueError("unsupported cache schema")
        for name, digest in self.manifest["artifacts"].items():
            if sha256_file(self.directory / name) != digest:
                raise ValueError("cache checksum mismatch")
        self.quality = json.loads((self.directory / "quality.json").read_bytes())

    def __iter__(self):
        def events():
            file = pq.ParquetFile(self.directory / "events.parquet")
            if file.schema_arrow != EVENT_SCHEMA:
                raise ValueError("cache event schema mismatch")
            for batch in file.iter_batches(batch_size=4096):
                for row in batch.to_pylist():
                    yield decode_event(row)
        yield from checked_replay(events())


def prepare_dataset(paths, instruments, cache_root, *, metadata_provenance=None, **options):
    """Paths are in manifest order. Options are the raw reader's options/limits."""
    paths = tuple(Path(p) for p in paths)
    # Tuple-key source mappings need an unambiguous portable representation.
    key_options = dict(options)
    if key_options.get("source_mapping") is not None:
        key_options["source_mapping"] = sorted([list(k), list(v)] for k, v in key_options["source_mapping"].items())
    identity = {"cache_version": CACHE_VERSION, "parser_version": PARSER_VERSION,
                "arrow_version": pa.__version__, "inputs": [sha256_file(p) for p in paths],
                "instruments": value(instruments), "metadata_provenance": metadata_provenance,
                "options": value(key_options)}
    key = hashlib.sha256(canonical(identity)).hexdigest()
    root = Path(cache_root)
    root.mkdir(parents=True, exist_ok=True)
    destination = root / key
    if destination.exists():
        return NormalizedDataset(destination)
    diagnostics = ReplayDiagnostics()
    events = tuple(iter_merged_events(paths, instruments, diagnostics=diagnostics, **options))
    # Detect files changed while preprocessing, rather than publishing under a stale key.
    if identity["inputs"] != [sha256_file(p) for p in paths]:
        raise ValueError("inputs changed during normalization")
    temporary = Path(tempfile.mkdtemp(prefix=".prepare-", dir=root))
    try:
        with pq.ParquetWriter(temporary / "events.parquet", EVENT_SCHEMA, compression="NONE",
                              use_dictionary=False, write_statistics=False) as writer:
            for offset in range(0, len(events), 4096):
                writer.write_table(pa.Table.from_pylist([encode_event(e) for e in events[offset:offset+4096]], schema=EVENT_SCHEMA))
        (temporary / "quality.json").write_bytes(canonical(data_quality(events, instruments)))
        manifest = {**identity, "key": key, "event_count": len(events),
                    "diagnostics": value(diagnostics),
                    "artifacts": {name: sha256_file(temporary / name)
                                  for name in ("events.parquet", "quality.json")}}
        (temporary / "manifest.json").write_bytes(canonical(manifest))
        try:
            temporary.rename(destination)
        except OSError:
            if not destination.exists():
                raise
        return NormalizedDataset(destination)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
