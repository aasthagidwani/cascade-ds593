#!/usr/bin/env python3
"""Run the D3/D4 reproductions against a Cascade checkout (Docker must be running).

    python run.py <path-to-checkout>             PASS/FAIL check; exit 0 means both are fixed
    python run.py <path-to-checkout> d3          only D3 (or d4)
    python run.py <path-to-checkout> original    the two original audit probes (print only)
    python run.py <path-to-checkout> shop        D1, D2 and shop-D4 checks (PASS/FAIL, about 3 minutes)

It tests the checkout's current files, uncommitted edits included. It works on a temporary copy,
so the checkout is not modified. Own Compose project, no host ports, synthetic data only.
"""
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    repo = pathlib.Path(sys.argv[1]).resolve()
    if not (repo / "eval" / "compose.yaml").exists() or not (repo / "services").is_dir():
        sys.exit(f"{repo} is not a Cascade checkout with eval/ and services/")
    args = sys.argv[2:]
    if args not in ([], ["d3"], ["d4"], ["original"], ["shop"]):
        sys.exit(__doc__)
    modules = {"original": [["audit_probe"], ["audit_probe2"]], "shop": [["check_shop"]]}.get(
        args[0] if args else "", [["check", *args]])

    work = pathlib.Path(tempfile.mkdtemp(prefix="cascade-repro-"))
    skip = shutil.ignore_patterns(".build", "results", "__pycache__")
    shutil.copytree(repo / "eval", work / "eval", ignore=skip)
    shutil.copytree(repo / "services", work / "eval" / ".build" / "final" / "services", ignore=skip)
    for probe in (HERE / "probes").glob("*.py"):
        shutil.copy(probe, work / "eval" / "harness")

    env = dict(os.environ, APP="final", CASCADE_GUARDS="1", EVAL_MODE="final",
               WORKER="/app/worker.py", MAX_ATTEMPTS="5")
    compose = ["docker", "compose", "-p", "cascade-repro-d3d4", "-f", str(work / "eval" / "compose.yaml")]
    status = 0
    try:
        subprocess.run([*compose, "up", "-d", "--build", "--wait"], env=env, check=True, stdout=sys.stderr)
        subprocess.run([*compose, "build", "runner"], env=env, check=True, stdout=sys.stderr)
        for module in modules:
            run = subprocess.run([*compose, "run", "--rm", "runner", "python", "-m", f"harness.{module[0]}", *module[1:]], env=env)
            status = status or run.returncode
    finally:
        subprocess.run([*compose, "--profile", "run", "down", "-v", "--remove-orphans"], env=env, stdout=sys.stderr)
        shutil.rmtree(work, ignore_errors=True)
    sys.exit(status)


if __name__ == "__main__":
    main()
