"""tisl 指令列入口。

CLI 與服務層共用同一個 :class:`~tisl.core.Pipeline`。
兩者在「跑了什麼、留下什麼證據」上不可能分歧——因為它們根本是同一段程式碼。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from . import records, registry
from .analysis import get as get_fitter
from .contracts import RunConfig, RunId, ScanAxis
from .core import Pipeline

_PACKAGE_MODULE_PATH = Path(__file__).resolve()
_PACKAGE_REPOSITORY_ROOT = _PACKAGE_MODULE_PATH.parents[2]
_LOCAL_DETERMINISTIC_REPLAY_ADAPTERS = frozenset({"sim", "artiq_sim", "artiq_program"})


def _now() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def _source_commit() -> tuple[str, bool]:
    try:
        repository_root = Path(
            subprocess.run(
                ["git", "-C", str(_PACKAGE_REPOSITORY_ROOT), "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
        ).resolve()
        if repository_root != _PACKAGE_REPOSITORY_ROOT.resolve():
            return "", True
        module_path = _PACKAGE_MODULE_PATH.relative_to(repository_root)
        subprocess.run(
            [
                "git",
                "-C",
                str(repository_root),
                "ls-files",
                "--error-unmatch",
                "--",
                str(module_path),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        sha = subprocess.run(
            ["git", "-C", str(repository_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        if not sha:
            return "", True
        dirty = bool(
            subprocess.run(
                ["git", "-C", str(repository_root), "status", "--porcelain"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
        )
        return sha, dirty
    except Exception:  # noqa: BLE001 —— executing module 不在 git checkout 就 fail closed
        return "", True


def _build_pipeline(
    cfg: RunConfig,
    *,
    out: str | None = None,
    source_state: tuple[str, bool] | None = None,
    **kw: Any,
) -> Pipeline:
    from .compiler import profile_store

    sha, dirty = source_state if source_state is not None else _source_commit()
    try:
        profile_sha256 = profile_store.sha256(profile_store.load(cfg.profile_id))
    except profile_store.ProfileStoreError:
        # Legacy callers may use a descriptive profile label rather than a
        # versioned DeviceProfile.  Keep the run possible, but leave the hash
        # empty so evidence is explicitly untraceable and replay rejects it.
        profile_sha256 = ""
    return Pipeline(
        registry.get(cfg.adapter, **kw),
        now=_now,
        analyzer=get_fitter(cfg.analysis),
        analysis_version="1.0.0",
        source_commit=sha,
        dirty=dirty,
        profile_sha256=profile_sha256,
        raw_writer=records.raw_writer(Path(out)) if out else None,
        analyzer_supports_nd=(cfg.analysis == "snapshot"),
    )


def _cfg(args: argparse.Namespace) -> RunConfig:
    return RunConfig(
        profile_id=args.profile,
        adapter=args.backend,
        axes=(ScanAxis("raman", "time", args.start, args.stop, args.points),),
        shots=args.shots,
        seed=args.seed,
        analysis=args.analysis,
        label=args.label,
    )


def cmd_devices(_args: argparse.Namespace) -> int:
    for bid, d in sorted(registry.all_descriptors().items()):
        cap = d.capability
        print(
            f"{bid:<16} max_claim={cap.max_claim_level.value:<20} synthetic={str(cap.synthetic):<5} {d.summary}"
        )
    return 0


def _device_database(args: argparse.Namespace) -> Any | None:
    from .core import DeviceDatabaseError, load_device_database

    try:
        text = args.path.read_text(encoding="utf-8")
        return load_device_database(text)
    except (OSError, DeviceDatabaseError) as exc:
        print(
            json.dumps(
                {"valid": False, "path": str(args.path), "error": str(exc)},
                ensure_ascii=False,
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return None


def _print_json(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True))


def cmd_control_store_verify(args: argparse.Namespace) -> int:
    from .service.control_store_ops import (
        ControlStoreOperationsError,
        verify_control_store,
    )

    try:
        report = verify_control_store(args.store, full=args.full)
    except ControlStoreOperationsError as exc:
        _print_json({"valid": False, "verified": False, "error": str(exc)})
        return 2
    _print_json(report.to_public_dict())
    return 0 if report.valid else 1


def cmd_control_store_backup(args: argparse.Namespace) -> int:
    from .service.control_store_ops import (
        ControlStoreInvalid,
        ControlStoreOperationsError,
        backup_control_store,
    )

    try:
        result = backup_control_store(args.store, args.output)
    except ControlStoreInvalid as exc:
        _print_json(exc.report.to_public_dict())
        return 1
    except ControlStoreOperationsError as exc:
        _print_json({"valid": False, "verified": False, "error": str(exc)})
        return 2
    _print_json(result.to_public_dict())
    return 0


def cmd_device_db_validate(args: argparse.Namespace) -> int:
    database = _device_database(args)
    if database is None:
        return 2
    _print_json(
        {
            "valid": True,
            "path": str(args.path),
            "schema_version": database.schema_version,
            "profile": database.profile,
            "device_count": len(database.device_specs()),
            "alias_count": len(database.aliases),
        }
    )
    return 0


def cmd_device_db_list(args: argparse.Namespace) -> int:
    database = _device_database(args)
    if database is None:
        return 2
    _print_json(database.to_dict())
    return 0


def cmd_device_db_describe(args: argparse.Namespace) -> int:
    from .core import DeviceDatabaseError

    database = _device_database(args)
    if database is None:
        return 2
    try:
        payload = database.describe(args.name)
    except DeviceDatabaseError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False, sort_keys=True), file=sys.stderr)
        return 2
    _print_json(payload)
    return 0


def cmd_profiles(args: argparse.Namespace) -> int:
    """列出裝置設定檔。與 ``GET /api/v1/profiles`` 讀同一個 store——

    CLI 與 HTTP 看到不同的 profile 清單，會是一個非常難查的問題。
    """
    from .compiler import profile_store

    try:
        profiles = profile_store.available()
    except profile_store.ProfileStoreError as exc:
        print(f"error: {exc}")
        return 2

    for device_id, profile in sorted(profiles.items()):
        origin = "builtin" if device_id in profile_store.builtin() else "file"
        print(
            f"{device_id:<20} {profile.modality:<22} {profile.addressing:<9} "
            f"laser_free={profile.laser_free_scope:<6} [{origin}] "
            f"sha256={profile_store.sha256(profile)[:12]}"
        )
        if args.verbose:
            for note in profile.notes:
                print(f"    · {note}")
    if not os.environ.get(profile_store.PROFILE_DIR_ENV):
        print(
            f"\n（只有內建參考值。設 {profile_store.PROFILE_DIR_ENV} 指向你自己的 "
            f"profile 目錄；profiles/*.json 是可以複製的範本。）"
        )
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    cfg = _cfg(args)
    result = _build_pipeline(cfg, out=args.out).run(cfg)
    ev = result.evidence
    print(f"run_id       : {result.run_id}")
    print(
        f"terminal     : {result.terminal_state.value}{' (partial)' if result.is_partial else ''}"
    )
    print(f"points       : {result.completed_points}/{result.total_points}")
    if result.fit:
        print("fit          : " + ", ".join(f"{k}={v:.5g}" for k, v in sorted(result.fit.items())))
    print(f"claim level  : {ev.claim_level.value}")
    print(f"hw-eligible  : {ev.hardware_claim_eligible}")
    if ev.acceptance:
        verdict = "accepted" if ev.acceptance.accepted else "REJECTED"
        print(f"acceptance   : {verdict} [{ev.acceptance.rule_id} v{ev.acceptance.rule_version}]")
        for reason in ev.acceptance.reasons:
            print(f"               - {reason}")
    print("does not prove:")
    for item in ev.does_not_prove:
        print(f"               - {item}")
    if args.out:
        path = records.save(cfg, result, Path(args.out))
        print(f"evidence     : {path}")
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    """重跑並比對證據包 hash。**這是可重現性的可執行定義。**"""
    record_path = Path(args.record)
    try:
        payload = records.load(record_path)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        _print_json({"admitted": False, "error": f"record cannot be loaded: {exc}"})
        return 2

    deployed_commit, deployed_dirty = _source_commit()
    if deployed_dirty:
        _print_json(
            {
                "admitted": False,
                "error": "replay requires a clean deployed source tree",
            }
        )
        return 2
    verification = records.verify_record(
        payload,
        artifact_root=record_path.resolve().parent,
        expected_source_commit=deployed_commit,
    )
    if not verification.admitted:
        _print_json({"admitted": False, "verification": verification.to_dict()})
        return 2

    cfg = records.config_from_record(payload)
    if cfg.adapter not in _LOCAL_DETERMINISTIC_REPLAY_ADAPTERS:
        _print_json(
            {
                "admitted": False,
                "error": (
                    f"adapter {cfg.adapter!r} is not replay-safe: replay is limited to "
                    "the explicit local deterministic adapter allowlist"
                ),
            }
        )
        return 2
    descriptor = registry.all_descriptors().get(cfg.adapter)
    if descriptor is None:
        _print_json({"admitted": False, "error": f"record names unknown adapter {cfg.adapter!r}"})
        return 2
    capability = descriptor.capability
    if not capability.synthetic or capability.requires_human_approval:
        _print_json(
            {
                "admitted": False,
                "error": (
                    f"adapter {cfg.adapter!r} is not replay-safe: replay requires a "
                    "synthetic lane with no human approval or physical side effects"
                ),
            }
        )
        return 2

    recorded_run_id = RunId(payload["evidence"]["run_id"])
    expected = payload["evidence_sha256"]
    raw_was_recorded = payload.get("evidence", {}).get("raw_data") is not None
    if raw_was_recorded:
        with tempfile.TemporaryDirectory(prefix="tisl-replay-") as output:
            result = _build_pipeline(
                cfg,
                out=output,
                source_state=(deployed_commit, deployed_dirty),
            ).run(
                cfg,
                run_id=recorded_run_id,
            )
    else:
        result = _build_pipeline(
            cfg,
            source_state=(deployed_commit, deployed_dirty),
        ).run(cfg, run_id=recorded_run_id)
    actual = result.evidence.content_sha256()
    ok = actual == expected
    print(f"record   : {args.record}")
    print(f"expected : {expected}")
    print(f"actual   : {actual}")
    print("verdict  : " + ("MATCH — byte-identical replay" if ok else "MISMATCH"))
    if not ok:
        print("           非決定性的來源通常是：seed 未設定、分析版本改了、或設定不同。")
    return 0 if ok else 1


def cmd_trace(args: argparse.Namespace) -> int:
    payload = records.load(Path(args.record))
    links = records.trace(payload)
    missing = records.missing_links(links)
    declared_missing = payload.get("evidence", {}).get("missing_links")
    if isinstance(declared_missing, list):
        missing = list(
            dict.fromkeys(
                (
                    *missing,
                    *(link for link in declared_missing if isinstance(link, str) and link),
                )
            )
        )
    else:
        missing.append("evidence_missing_links")
    for item in links:
        value = item["value"]
        shown = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)[:60]
        print(f"[{item['status']:^7}] {item['link']:<26}{item['question']:<16}{shown}")
    print()
    if missing:
        print(f"NOT TRACEABLE — {len(missing)} link(s) missing: {missing}")
        return 1
    na = [x["link"] for x in links if x["status"] == records.STATUS_NA]
    print("fully traceable" + (f"  (n/a for this run: {na})" if na else ""))
    return 0


def cmd_faultlab(args: argparse.Namespace) -> int:
    from .adapters.fake_hardware import FAILURE_CATALOG, fault_for

    names = FAILURE_CATALOG if args.failure is None else (args.failure,)
    print(f"{'failure':<24}{'kind':<24}{'retry':<7}{'terminal':<12}message")
    print("-" * 110)
    for name in names:
        fault = fault_for(name)
        print(
            f"{name:<24}{fault.kind.value:<24}{str(fault.retryable):<7}"
            f"{fault.kind.terminal_hint:<12}{fault.user_message}"
        )
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from .service import serve

    sha, _ = _source_commit()
    serve(host=args.host, port=args.port, source_commit=sha)
    return 0


def cmd_gui(args: argparse.Namespace) -> int:
    """Launch the optional PyQt6 client without importing Qt in headless commands."""
    try:
        from .gui.app import run_gui
    except ModuleNotFoundError as exc:
        if exc.name and exc.name.startswith("PyQt6"):
            print(
                "PyQt6 is not installed. Install the desktop extra with: "
                "python -m pip install -e '.[gui]'",
                file=sys.stderr,
            )
            return 2
        raise
    api_url = args.api_url or f"http://{args.host}:{args.port}"
    try:
        return run_gui(
            api_url=api_url,
            bearer_token=os.environ.get("TISL_API_BEARER_TOKEN"),
            start_server=args.start_server,
            server_host=args.host,
            server_port=args.port,
        )
    except OSError as exc:
        print(f"cannot start desktop API server: {exc}", file=sys.stderr)
        return 2


def _autocal_submit() -> Any:
    """Submit port for ``tisl autocal maintain``: run each RunConfig synchronously through
    the same Pipeline ``tisl run`` uses, mapping non-completed runs to a typed failure."""
    from .calibration.procedures import SubmitFailure

    def submit(cfg: RunConfig) -> Any:
        try:
            result = _build_pipeline(cfg).run(cfg)
        except Exception as exc:  # noqa: BLE001 - the port must classify, not leak
            raise SubmitFailure("infra", f"{type(exc).__name__}: {exc}") from exc
        if result.terminal_state.value != "completed":
            raise SubmitFailure("incomplete_data", f"run ended {result.terminal_state.value}")
        return result

    return submit


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tisl", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    from .calibration.cli import add_autocal_parser

    add_autocal_parser(sub, submit_factory=_autocal_submit)

    sub.add_parser(
        "devices", help="list execution lanes and their claim-level ceilings"
    ).set_defaults(fn=cmd_devices)

    from importlib.resources import files

    default_device_db = files("tisl.device_db").joinpath("magic-reference.json")
    device_db = sub.add_parser(
        "device-db", help="validate and inspect a declarative device database"
    )
    device_db_sub = device_db.add_subparsers(dest="device_db_command", required=True)
    device_db_validate = device_db_sub.add_parser("validate", help="validate schema and aliases")
    device_db_validate.add_argument("--path", type=Path, default=default_device_db)
    device_db_validate.set_defaults(fn=cmd_device_db_validate)
    device_db_list = device_db_sub.add_parser("list", help="list the normalized database as JSON")
    device_db_list.add_argument("--path", type=Path, default=default_device_db)
    device_db_list.set_defaults(fn=cmd_device_db_list)
    device_db_describe = device_db_sub.add_parser("describe", help="describe one device or alias")
    device_db_describe.add_argument("name")
    device_db_describe.add_argument("--path", type=Path, default=default_device_db)
    device_db_describe.set_defaults(fn=cmd_device_db_describe)

    control_store = sub.add_parser(
        "control-store", help="verify or back up the durable controller store"
    )
    control_store_sub = control_store.add_subparsers(dest="control_store_command", required=True)
    control_store_verify = control_store_sub.add_parser(
        "verify", help="verify a database or backup without changing it"
    )
    control_store_verify.add_argument("--store", type=Path, required=True)
    control_store_verify.add_argument("--full", action="store_true")
    control_store_verify.set_defaults(fn=cmd_control_store_verify)
    control_store_backup = control_store_sub.add_parser(
        "backup", help="create a verified online backup in a new directory"
    )
    control_store_backup.add_argument("--store", type=Path, required=True)
    control_store_backup.add_argument("--output", type=Path, required=True)
    control_store_backup.set_defaults(fn=cmd_control_store_backup)

    pf = sub.add_parser("profiles", help="list device profiles (built-in plus TISL_PROFILE_DIR)")
    pf.add_argument("-v", "--verbose", action="store_true", help="also print each profile's notes")
    pf.set_defaults(fn=cmd_profiles)

    run = sub.add_parser("run", help="run a scan on a lane")
    run.add_argument("--profile", default="raman-reference")
    run.add_argument("--backend", default="sim")
    run.add_argument("--start", type=float, default=0.0)
    run.add_argument("--stop", type=float, default=12.0)
    run.add_argument("--points", type=int, default=25)
    run.add_argument("--shots", type=int, default=200)
    run.add_argument("--seed", type=int, default=None)
    run.add_argument("--analysis", default="rabi")
    run.add_argument("--label", default="run")
    run.add_argument("--out", default=None, help="directory to write the evidence record into")
    run.set_defaults(fn=cmd_run)

    rp = sub.add_parser("replay", help="re-run a recorded run and compare evidence hashes")
    rp.add_argument("record")
    rp.set_defaults(fn=cmd_replay)

    tr = sub.add_parser("trace", help="walk the provenance links of a recorded run")
    tr.add_argument("record")
    tr.set_defaults(fn=cmd_trace)

    fl = sub.add_parser("faultlab", help="show the failure catalogue and how each is classified")
    fl.add_argument("--failure", default=None)
    fl.set_defaults(fn=cmd_faultlab)

    sv = sub.add_parser("serve", help="run the loopback-only HTTP/SSE service")
    sv.add_argument(
        "--host",
        default="127.0.0.1",
        help="numeric IPv4 or IPv6 loopback bind address only; no hostnames",
    )
    sv.add_argument("--port", type=int, default=8420)
    sv.set_defaults(fn=cmd_serve)

    gui = sub.add_parser("gui", help="launch the PyQt6 desktop control studio")
    gui.add_argument(
        "--api-url", default=None, help="existing backend base URL (default: http://HOST:PORT)"
    )
    gui.add_argument(
        "--start-server", action="store_true", help="also start an in-process local API server"
    )
    gui.add_argument(
        "--host", default="127.0.0.1", help="host used by --start-server and the default API URL"
    )
    gui.add_argument(
        "--port", type=int, default=8420, help="port used by --start-server and the default API URL"
    )
    gui.set_defaults(fn=cmd_gui)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())
