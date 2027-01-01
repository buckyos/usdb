"""A narrow Docker command recorder for testing the real native shell helpers."""

from pathlib import Path


def install_docker_recorder(directory: Path) -> Path:
    directory.mkdir()
    binary = directory / "docker"
    binary.write_text('''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["NATIVE_DOCKER_CALLS"], "a") as output:
    output.write(json.dumps(args) + "\\n")
if args[0] == "compose":
    if "exec" in args:
        ready = os.environ.get("NATIVE_CORE_READY", "1") == "1"
        normal = dict(schema_version="usdb-bitcoin-assumeutxo:v1", rpc_available=True,
                      tip_ready=ready, bootstrap_ready=ready, active_height=935000)
        print(os.environ.get("NATIVE_CORE_REPLY", json.dumps(normal)))
        raise SystemExit(0 if ready else 1)
    if "ps" in args:
        print("fixture-container")
elif args[0] == "ps":
    if os.environ.get("NATIVE_INVENTORY_ERROR"):
        raise SystemExit(1)
    if args[-1].endswith("-bitcoin") and "NATIVE_INVENTORY" in os.environ:
        print("a" * 64)
elif args[0] == "inspect" and "--format" not in args:
    print(os.environ["NATIVE_INVENTORY"])
elif args[0] == "inspect":
    print("exited:" + os.environ.get("NATIVE_OBSERVER_EXIT", "0"))
elif args[0] not in ("update", "network"):
    raise SystemExit("Unexpected Docker operation: " + args[0])
''')
    binary.chmod(0o755)
    return directory


def mock_guard_memory(directory: Path, size: int) -> None:
    """Use the fixture VM capacity in the guard subprocess, independent of CI worker RAM."""
    import sys
    python = directory / "python3"
    python.write_text(f"""#!{sys.executable}
import os, pathlib, runpy, sys
if pathlib.Path(sys.argv[1]).name != "node_resource_guard.py":
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
sys.argv.pop(0)
sys.path.insert(0, str(pathlib.Path(sys.argv[0]).parent))
import resource_policy
resource_policy.effective_memory_bytes = lambda: {size}
runpy.run_path(sys.argv[0], run_name="__main__")
""")
    python.chmod(0o755)
