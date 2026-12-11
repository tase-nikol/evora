#!/usr/bin/env python3
"""Bundle the pure-Python part of Evora for the in-browser playground.

Usage: scripts/build_playground_bundle.py <site_dir>
Writes <site_dir>/playground/evora-src.json ({"evora/app.py": "<source>", ...}).
Only modules that import without redis/aio-pika/opentelemetry are included.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILES = [
    "evora/__init__.py", "evora/app.py", "evora/codec.py", "evora/core.py",
    "evora/errors.py", "evora/runtime.py",
    "evora/brokers/__init__.py", "evora/brokers/base.py", "evora/brokers/memory.py",
    "evora/idempotency/__init__.py", "evora/idempotency/base.py",
    "evora/idempotency/memory_store.py",
    "evora/observability/__init__.py", "evora/observability/telemetry.py",
    "evora/observability/telemetry_simple.py",
]

out_dir = Path(sys.argv[1]) / "playground"
out_dir.mkdir(parents=True, exist_ok=True)
bundle = {f: (ROOT / f).read_text() for f in FILES}
(out_dir / "evora-src.json").write_text(json.dumps(bundle))
print(f"playground bundle: {len(bundle)} files, {sum(map(len, bundle.values()))//1024} KiB")
