"""Embed the actual benchmark compile command, source identity and selected tuple."""
import hashlib
import json
import shlex
import subprocess
import sys
from pathlib import Path

root, build = map(Path, sys.argv[1:3])
compiler, link_flags, options, driver, deps = sys.argv[3:]
commands = json.loads((build / "compile_commands.json").read_text())
command = next(c["command"] for c in commands if c["file"].endswith("/queue_benchmark.cpp"))
flags = shlex.split(command)
flags = flags[1:flags.index("-o")]
flags = [f.replace(str(build), "<build>").replace(str(root), "<engine>") for f in flags]
digest = hashlib.sha256()
sources = (p for d in ("src", "bench", "cmake") for p in (root / d).rglob("*")
           if p.name == "CMakeLists.txt" or p.suffix in {".cpp", ".hpp", ".py", ".cmake", ".in"})
for path in sorted(sources) + [root / "CMakeLists.txt"]:
    digest.update(str(path.relative_to(root)).encode() + b"\0" + path.read_bytes() + b"\0")
rev = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True)
keys = "implementation memory_order alignment cached_indices mask_index wait_policy capacity message_bytes profile".split()
info = dict(zip(keys, options.split(","), strict=True))
if info["implementation"] != "spsc":
    info.update(memory_order="mutex" if info["implementation"] == "mutex" else "acq_rel",
                alignment="default" if info["implementation"] == "mutex" else "64",
                cached_indices="OFF", mask_index="ON")
# Native code generation can differ across hosts with identical literal -march=native flags.
target_flags = [f for f in flags if f.startswith("-m")]
macros = subprocess.check_output([driver, *target_flags, "-dM", "-E", "-x", "c++", "-"], input=b"")
info.update(compiler=compiler, target_macros_sha256=hashlib.sha256(macros).hexdigest(),
            dependencies=deps, compile_flags=flags, link_flags=shlex.split(link_flags.replace(";", " ")),
            source_sha256=digest.hexdigest(), revision=rev.stdout.strip() or "unversioned",
            baseline_sha256=hashlib.sha256((root / "src/include/legacy_spsc.hpp").read_bytes()).hexdigest())
info["build_id"] = hashlib.sha256(json.dumps(info, sort_keys=True).encode()).hexdigest()
out = build / "generated/build_identity.hpp"
contents = '#pragma once\ninline constexpr char build_manifest[] = ' + json.dumps(json.dumps(info)) + ';\n'
if not out.exists() or out.read_text() != contents:
    out.write_text(contents)
