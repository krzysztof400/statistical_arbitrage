"""Configure one native queue variant, gate timing on correctness, and archive results."""
import argparse
import json
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("implementation", choices=("spsc", "legacy_spsc", "mutex"))
    parser.add_argument("--build-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--catch2-source", type=Path)
    parser.add_argument("--define", action="append", default=[], metavar="ARB_OPTION=VALUE")
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--messages", type=int, default=100000)
    parser.add_argument("--warmup", type=int, default=10000)
    parser.add_argument("--producer-cpu", type=int)
    parser.add_argument("--consumer-cpu", type=int)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    args.build_root.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix=args.implementation + "-", dir=args.output))
    build = Path(tempfile.mkdtemp(prefix=args.implementation + "-", dir=args.build_root))
    options = ["-DARB_QUEUE_IMPL=" + args.implementation]
    keys = {"ARB_MEMORY_ORDER", "ARB_MASK_INDEX", "ARB_CACHED_INDICES", "ARB_QUEUE_ALIGN",
            "ARB_WAIT_POLICY", "ARB_QUEUE_CAPACITY", "ARB_MESSAGE_BYTES"}
    for item in args.define:
        if item.partition("=")[0] not in keys or "=" not in item:
            parser.error("unsupported queue option " + item)
        options.append("-D" + item)
    if args.catch2_source:
        options.append("-DFETCHCONTENT_SOURCE_DIR_CATCH2=" + str(args.catch2_source.resolve()))

    with (run / "verification.log").open("w") as log:
        def execute(command):
            log.write(json.dumps(list(map(str, command))) + "\n")
            log.flush()
            subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=True)

        for profile in ("tsan", "benchmark"):
            directory = build / profile
            execute(["cmake", "-S", ROOT, "-B", directory, "-G", "Ninja",
                     "-DARB_COMPILER_PROFILE=" + profile, *options])
            targets = ["queue_tests"] if profile == "tsan" else ["queue_tests", "queue_benchmark"]
            execute(["cmake", "--build", directory, "--parallel", str(args.jobs), "--target", *targets])
            execute(["ctest", "--test-dir", directory, "-R", "^queue_correctness$", "--output-on-failure"])
        binary = build / "benchmark/bench/queue_benchmark"
        controls = ["--messages", str(args.messages), "--warmup", str(args.warmup)]
        for name in ("producer_cpu", "consumer_cpu"):
            cpu = getattr(args, name)
            if cpu is not None:
                controls.extend(["--" + name.replace("_", "-"), str(cpu)])
        execute([binary, *controls, "--output", run])
    manifest_path, = run.glob("*/manifest.json")
    manifest = json.loads(manifest_path.read_text())
    identity = json.loads(subprocess.check_output([binary, "--build-info"]))
    if manifest["implementation"] != args.implementation or any(manifest[k] != v for k, v in identity.items()):
        raise RuntimeError("measurement manifest disagrees with compiled variant")
    print(manifest_path)


if __name__ == "__main__":
    main()
