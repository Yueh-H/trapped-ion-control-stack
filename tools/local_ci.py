#!/usr/bin/env python3
"""Run the CI gates on this machine when the hosted runner is unavailable.

This mirrors ``.github/workflows/ci.yml`` job for job so a local pass means the
same thing a hosted pass means. It deliberately does not invent a weaker gate:
an interpreter that is missing is reported as NOT RUN rather than skipped
quietly, because a matrix entry nobody executed must never read as green.

    python tools/local_ci.py                 # every job, every interpreter
    python tools/local_ci.py --quick         # lint, typing and one test run
    python tools/local_ci.py --python 3.13   # one matrix entry
    python tools/local_ci.py --job publication

Interpreter venvs are cached under ``.ci-venvs/`` and reused; pass ``--fresh``
to rebuild them.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENV_ROOT = ROOT / ".ci-venvs"
LOCK_DIR = ROOT / ".tisl" / "local-ci.lock"

# The hosted matrix. `lint`, `typing`, coverage and the publication scan run on
# the newest entry there, so they run on the newest entry here too.
TEST_MATRIX = ("3.11", "3.12", "3.13", "3.14")
MACOS_SMOKE_MATRIX = ("3.11", "3.14")
PRIMARY = TEST_MATRIX[-1]

MACOS_SMOKE_TESTS = (
    "tests/unit/test_atomic_persistence.py",
    "tests/unit/test_control_persistence.py",
    "tests/unit/test_run_manager_persistence.py",
    "tests/unit/test_run_ids.py",
)

VENDOR_IMPORT = re.compile(r"^\s*(from|import)\s+(artiq|dax)(\.|\s|$)", re.MULTILINE)


class Result:
    """One reported gate outcome."""

    def __init__(self, job: str, name: str, status: str, detail: str = "") -> None:
        self.job, self.name, self.status, self.detail = job, name, status, detail


RESULTS: list[Result] = []


def acquire_local_ci_lock() -> bool:
    """Own the shared workspace lock, or accept an exact inherited token."""

    inherited_dir = os.environ.get("TISL_LOCAL_CI_LOCK_DIR")
    inherited_pid = os.environ.get("TISL_LOCAL_CI_LOCK_PID")
    pid_file = LOCK_DIR / "pid"
    inherited_live = False
    if inherited_pid and inherited_pid.isdigit():
        try:
            os.kill(int(inherited_pid), 0)
        except OSError:
            pass
        else:
            inherited_live = True
    if (
        inherited_dir == str(LOCK_DIR)
        and inherited_pid
        and inherited_live
        and pid_file.is_file()
        and pid_file.read_text(encoding="utf-8").strip() == inherited_pid
    ):
        return False

    LOCK_DIR.parent.mkdir(parents=True, exist_ok=True)
    try:
        LOCK_DIR.mkdir()
    except FileExistsError as exc:
        recorded = pid_file.read_text(encoding="utf-8").strip() if pid_file.is_file() else "?"
        raise RuntimeError(
            f"another local CI command is running (or its lock is stale): "
            f"{LOCK_DIR} (pid {recorded})"
        ) from exc
    try:
        pid_file.write_text(f"{os.getpid()}\n", encoding="utf-8")
    except BaseException:
        LOCK_DIR.rmdir()
        raise
    os.environ["TISL_LOCAL_CI_LOCK_DIR"] = str(LOCK_DIR)
    os.environ["TISL_LOCAL_CI_LOCK_PID"] = str(os.getpid())
    return True


def release_local_ci_lock(owned: bool) -> None:
    if not owned:
        return
    pid_file = LOCK_DIR / "pid"
    recorded = pid_file.read_text(encoding="utf-8").strip() if pid_file.is_file() else ""
    if recorded != str(os.getpid()):
        raise RuntimeError(f"refusing to remove a local CI lock owned by pid {recorded or '?'}")
    pid_file.unlink()
    LOCK_DIR.rmdir()


def record(job: str, name: str, status: str, detail: str = "") -> bool:
    RESULTS.append(Result(job, name, status, detail))
    mark = {"PASS": "ok", "FAIL": "FAIL", "NOT RUN": "--"}[status]
    print(f"  [{mark:>4}] {name}{f' — {detail}' if detail else ''}", flush=True)
    return status == "PASS"


def run(
    command: Sequence[str | Path],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    capture: bool = True,
) -> subprocess.CompletedProcess[str]:
    merged = {**os.environ, "QT_QPA_PLATFORM": "offscreen", **(env or {})}
    return subprocess.run(
        [str(part) for part in command],
        cwd=str(cwd or ROOT),
        env=merged,
        capture_output=capture,
        text=True,
        check=False,
    )


def gate(job: str, name: str, command: Sequence[str | Path], **kwargs: object) -> bool:
    proc = run(command, **kwargs)  # type: ignore[arg-type]
    if proc.returncode == 0:
        return record(job, name, "PASS")
    lines = [
        line.strip()
        for line in ((proc.stdout or "") + (proc.stderr or "")).splitlines()
        if line.strip()
    ]
    # A closing brace or a bare table row says nothing; prefer a line that names
    # the problem, and fall back to the tail only when none does.
    interesting = [
        line for line in lines
        if re.search(r"error|fail|not |missing|invalid|refus|reject|traceback|assert",
                     line, re.IGNORECASE)
    ]
    chosen = (interesting or lines)[-1] if lines else f"exit {proc.returncode}"
    return record(job, name, "FAIL", chosen[:120])


def working_tree_is_clean() -> bool:
    """The hosted runner checks out a clean tree; a dirty one changes provenance."""
    proc = run(["git", "status", "--porcelain"])
    return proc.returncode == 0 and not proc.stdout.strip()


def find_interpreter(version: str) -> Path | None:
    """Locate a CPython of this exact minor version, preferring uv's managed set."""
    found = shutil.which(f"python{version}")
    if found:
        return Path(found)
    if shutil.which("uv"):
        proc = run(["uv", "python", "find", version])
        candidate = proc.stdout.strip()
        if proc.returncode == 0 and candidate and Path(candidate).exists():
            return Path(candidate)
    return None


def ensure_venv(version: str, *, fresh: bool) -> Path | None:
    """Create (or reuse) the venv for one matrix entry and install the project."""
    interpreter = find_interpreter(version)
    if interpreter is None:
        return None
    target = VENV_ROOT / version
    python = target / "bin" / "python"
    if fresh and target.exists():
        shutil.rmtree(target)
    if not python.exists():
        print(f"  ...creating {target.relative_to(ROOT)} from {interpreter}", flush=True)
        if run([interpreter, "-m", "venv", target]).returncode != 0:
            return None
    stamp = target / ".installed"
    project = (ROOT / "pyproject.toml").stat().st_mtime
    if not stamp.exists() or float(stamp.read_text() or 0) < project:
        print(f"  ...installing project into {version}", flush=True)
        install = run([python, "-m", "pip", "install", "-q", "-e", ".[dev,gui]"])
        if install.returncode != 0:
            tail = (install.stderr or install.stdout).strip().splitlines()[-1:]
            record("test", f"install {version}", "FAIL", tail[0][:120] if tail else "")
            return None
        stamp.write_text(str(time.time()))
    return python


def job_test(version: str, *, quick: bool) -> None:
    print(f"\n=== test ({version}) ===", flush=True)
    python = ensure_venv(version, fresh=False)
    if python is None:
        record("test", f"test ({version})", "NOT RUN", "no CPython of this version")
        return
    primary = version == PRIMARY

    offenders = [
        path
        for folder in ("src", "tests", "demos", "plugins")
        for path in (ROOT / folder).rglob("*.py")
        if VENDOR_IMPORT.search(path.read_text(encoding="utf-8"))
    ]
    record(
        "test", f"no vendor runtime imports ({version})",
        "FAIL" if offenders else "PASS",
        ", ".join(str(p.relative_to(ROOT)) for p in offenders[:3]),
    )

    pytest_cmd: list[str | Path] = [python, "-m", "pytest", "-ra", "-q"]
    if primary:
        pytest_cmd += ["--cov=tisl", "--cov-branch", "--cov-report=term"]
    proc = run(pytest_cmd)
    output = (proc.stdout or "") + (proc.stderr or "")
    summary = [line for line in output.splitlines() if " passed" in line or " failed" in line]
    record(
        "test", f"tests ({version})",
        "PASS" if proc.returncode == 0 else "FAIL",
        summary[-1].strip()[:120] if summary else f"exit {proc.returncode}",
    )
    skipped = [line for line in output.splitlines() if line.startswith("SKIPPED")]
    record(
        "test", f"no skipped tests ({version})",
        "FAIL" if skipped else "PASS",
        skipped[0][:100] if skipped else "",
    )

    gate("test", f"SSOT in sync ({version})", [python, "tools/render_ssot.py", "--check"])
    gate("test", f"profiles in sync ({version})", [python, "tools/render_profiles.py", "--check"])

    if not primary:
        return
    gate("test", "lint", [python, "-m", "ruff", "check",
                          "src", "tests", "tools", "plugins", "demos", "benchmarks"])
    gate("test", "strict typing", [python, "-m", "mypy"])
    gate("test", "tree secret/publication scan",
         [python, "tools/check_publication.py", "--tree-only"])
    gate("test", "API answers without the desktop client",
         [python, "-c", API_WITHOUT_GUI])
    if quick:
        # --quick stops before the demo sweep and the CLI walk; those are the slow
        # half of the job and the summary must not imply they ran.
        return

    for demo in sorted((ROOT / "demos").glob("d*/run.py")):
        if not gate("test", f"demo {demo.parent.name}", [python, demo]):
            break

    with tempfile.TemporaryDirectory() as tmp:
        evidence = Path(tmp) / "ev"
        store = Path(tmp) / "control.sqlite3"
        ok = gate("test", "cli devices", [python, "-m", "tisl.cli", "devices"])
        ok &= gate("test", "cli faultlab", [python, "-m", "tisl.cli", "faultlab"])
        ok &= gate("test", "cli run", [python, "-m", "tisl.cli", "run",
                                       "--seed", "20260806", "--out", evidence])
        records = sorted(evidence.glob("*[0-9a-f].json")) if ok else []
        if records and not working_tree_is_clean():
            # Provenance omits source_tree_sha256 when the checkout is dirty, so the
            # traceability chain cannot close. That is the tree's state, not a defect
            # in the code, and it must not be reported as either a pass or a failure.
            for name in ("cli replay", "cli trace"):
                record("test", name, "NOT RUN",
                       "working tree is dirty; provenance omits source_tree_sha256")
        elif records:
            gate("test", "cli replay", [python, "-m", "tisl.cli", "replay", records[0]])
            gate("test", "cli trace", [python, "-m", "tisl.cli", "trace", records[0]])
        gate("test", "control-store verify",
             [python, "-c", CONTROL_STORE_INIT, str(store)])
        gate("test", "control-store backup",
             [python, "-m", "tisl.cli", "control-store", "backup",
              "--store", store, "--output", Path(tmp) / "backup"])


def job_macos_smoke() -> None:
    print("\n=== macos-smoke ===", flush=True)
    if platform.system() != "Darwin":
        record("macos-smoke", "macos-smoke", "NOT RUN", f"host is {platform.system()}")
        return
    for version in MACOS_SMOKE_MATRIX:
        python = ensure_venv(version, fresh=False)
        if python is None:
            record("macos-smoke", f"smoke ({version})", "NOT RUN", "no CPython of this version")
            continue
        gate("macos-smoke", f"smoke ({version})",
             [python, "-m", "pytest", "-q", *MACOS_SMOKE_TESTS])


def job_publication() -> None:
    print("\n=== publication-readiness ===", flush=True)
    python = ensure_venv(PRIMARY, fresh=False)
    if python is None:
        record("publication", "publication-readiness", "NOT RUN", f"no CPython {PRIMARY}")
        return
    env = {"SOURCE_DATE_EPOCH": "946684800"}
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        snapshot, replay = base / "snapshot", base / "replay"
        for name, target in (("snapshot", snapshot), ("replay", replay)):
            if not gate("publication", f"build {name}",
                        [python, "tools/build_public_snapshot.py", "--output", target], env=env):
                return
        for name, target in (("snapshot", snapshot), ("replay", replay)):
            commits = run(["git", "-C", target, "rev-list", "--count", "--all"]).stdout.strip()
            record("publication", f"{name} has one commit",
                   "PASS" if commits == "1" else "FAIL", f"rev-list={commits}")
            gate("publication", f"scan {name}",
                 [python, target / "tools" / "check_publication.py"], cwd=target, env=env)

        heads = [
            run(["git", "-C", target, "rev-parse", "HEAD"]).stdout.strip()
            for target in (snapshot, replay)
        ]
        record("publication", "snapshot is deterministic",
               "PASS" if heads[0] == heads[1] and heads[0] else "FAIL", heads[0][:12])

        archives = []
        for name, target, head in (("a", snapshot, heads[0]), ("b", replay, heads[1])):
            archive = base / f"source-{name}.tar.gz"
            proc = run(["git", "-C", target, "archive", "--format=tar",
                        "--prefix=tisl/", head], capture=True)
            if proc.returncode != 0:
                record("publication", "source archive", "FAIL", "git archive failed")
                return
            archive.write_bytes(
                subprocess.run(["gzip", "-nc"], input=proc.stdout.encode("utf-8", "surrogateescape"),
                               capture_output=True, check=False).stdout
            )
            archives.append(archive)
        record("publication", "source archive is byte-identical",
               "PASS" if archives[0].read_bytes() == archives[1].read_bytes() else "FAIL")

        dist = base / "dist"
        wheels_ok = gate("publication", "wheel: core",
                         [python, "-m", "pip", "wheel", snapshot,
                          "--no-deps", "--wheel-dir", dist], env=env)
        for plugin in ("tisl-script-example", "tisl-artiq-bridge"):
            wheels_ok &= gate("publication", f"wheel: {plugin}",
                              [python, "-m", "pip", "wheel", snapshot / "plugins" / plugin,
                               "--no-deps", "--wheel-dir", dist], env=env)
        if not wheels_ok:
            return

        release = base / "release-venv"
        interpreter = find_interpreter(PRIMARY)
        if interpreter is None or run([interpreter, "-m", "venv", release]).returncode != 0:
            record("publication", "isolated install", "FAIL", "could not create release venv")
            return
        release_python = release / "bin" / "python"
        gate("publication", "isolated install",
             [release_python, "-m", "pip", "install", "-q", "--no-index",
              "--find-links", dist, "tisl", "tisl-script-example", "tisl-artiq-bridge"])
        gate("publication", "pip check", [release_python, "-m", "pip", "check"])
        gate("publication", "plugin entry-point discovery",
             [release_python, "-c", PLUGIN_CONFORMANCE])
        gate("publication", "cli devices from the wheel",
             [release / "bin" / "tisl", "devices"])


API_WITHOUT_GUI = """
import json, threading, urllib.request
from tisl.service import API_PREFIX, RunManager, make_server
httpd = make_server(RunManager(source_commit="local-ci"), host="127.0.0.1", port=0)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{httpd.server_address[1]}"
for path in ("", "/health", "/lanes", "/plugins", "/profiles"):
    with urllib.request.urlopen(base + API_PREFIX + path, timeout=5) as r:
        assert r.status == 200, path
body = json.dumps({"qasm": "qubit[1] q;\\nx q[0];\\nmeasure q[0];\\n",
                   "profile": "raman-reference"}).encode()
req = urllib.request.Request(base + API_PREFIX + "/programs/compile", data=body,
                             headers={"Content-Type": "application/json"})
with urllib.request.urlopen(req, timeout=5) as r:
    assert json.load(r)["pulses"] > 0
httpd.shutdown()
assert "PyQt6" not in __import__("sys").modules
"""

CONTROL_STORE_INIT = """
import sys
from tisl.service import SqliteControlStore
SqliteControlStore(sys.argv[1])
"""

PLUGIN_CONFORMANCE = """
from tisl.registry import all_descriptors, plugin_catalog
descriptors = all_descriptors(refresh=True)
assert "trusted_script_demo" in descriptors
assert "artiq_bridge" in descriptors
by_id = {item["plugin_id"]: item for item in plugin_catalog()["plugins"]}
assert by_id["trusted_script_demo"]["config_schema"]["parameters"][0]["name"] == "contrast"
assert len(by_id["artiq_bridge"]["identity_sha256"]) == 64
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", action="append", metavar="X.Y",
                        help="only this matrix entry (repeatable)")
    parser.add_argument("--job", choices=("test", "macos", "publication"), action="append")
    parser.add_argument("--quick", action="store_true",
                        help="lint, typing and one interpreter's tests")
    parser.add_argument("--fresh", action="store_true", help="rebuild the cached venvs")
    parser.add_argument("--json", type=Path, help="also write the report here")
    args = parser.parse_args()

    VENV_ROOT.mkdir(exist_ok=True)
    if args.fresh:
        for existing in VENV_ROOT.iterdir():
            shutil.rmtree(existing, ignore_errors=True)

    versions = tuple(args.python) if args.python else (
        (PRIMARY,) if args.quick else TEST_MATRIX
    )
    jobs = set(args.job or (("test",) if args.quick else ("test", "macos", "publication")))

    started = time.time()
    dirty = not working_tree_is_clean()
    if dirty:
        print("NOTE: the working tree is dirty. The hosted runner uses a clean "
              "checkout, so provenance-dependent gates will report NOT RUN.")
    if "test" in jobs:
        for version in versions:
            job_test(version, quick=args.quick)
    if "macos" in jobs:
        job_macos_smoke()
    if "publication" in jobs:
        job_publication()

    print("\n" + "=" * 78)
    counts: dict[str, int] = {}
    for item in RESULTS:
        counts[item.status] = counts.get(item.status, 0) + 1
    for item in RESULTS:
        if item.status != "PASS":
            print(f"{item.status:>8}  {item.job:<12} {item.name} {item.detail}")
    print(f"{len(RESULTS)} gates in {time.time() - started:.0f}s | " +
          " ".join(f"{k}={v}" for k, v in sorted(counts.items())))

    if args.json:
        args.json.write_text(json.dumps(
            [{"job": r.job, "gate": r.name, "status": r.status, "detail": r.detail}
             for r in RESULTS], indent=1))

    if counts.get("FAIL"):
        print("LOCAL CI FAILED")
        return 1
    if counts.get("NOT RUN"):
        print("LOCAL CI PASSED, but some matrix entries did not run (listed above)")
        return 0
    full = (
        not args.quick
        and not dirty
        and set(versions) == set(TEST_MATRIX)
        and jobs == {"test", "macos", "publication"}
    )
    print(
        "LOCAL CI PASSED — every gate the hosted workflow runs"
        if full else
        "LOCAL CI PASSED for the selected gates (this was not the full workflow)"
    )
    return 0


if __name__ == "__main__":
    try:
        lock_owned = acquire_local_ci_lock()
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)
    try:
        sys.exit(main())
    finally:
        release_local_ci_lock(lock_owned)
