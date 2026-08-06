"""tisl 指令列入口。

CLI 與服務層共用同一個 :class:`~tisl.core.Pipeline`。
兩者在「跑了什麼、留下什麼證據」上不可能分歧——因為它們根本是同一段程式碼。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from . import records, registry
from .analysis import get as get_fitter
from .contracts import RunConfig, ScanAxis
from .core import Pipeline


def _now() -> str:
    return time.strftime("%Y%m%d-%H%M%S")


def _source_commit() -> tuple[str, bool]:
    try:
        sha = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True,
                             check=True).stdout.strip()
        dirty = bool(subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True,
                                    check=True).stdout.strip())
        return sha, dirty
    except Exception:  # noqa: BLE001 —— 不在 git repo 裡也要能跑
        return "unknown", True


def _build_pipeline(cfg: RunConfig, *, out: str | None = None, **kw):
    sha, dirty = _source_commit()
    return Pipeline(
        registry.get(cfg.adapter, **kw),
        now=_now,
        analyzer=get_fitter(cfg.analysis),
        analysis_version="1.0.0",
        source_commit=sha,
        dirty=dirty,
        raw_writer=records.raw_writer(Path(out)) if out else None,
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
        print(f"{bid:<16} max_claim={cap.max_claim_level.value:<20} synthetic={str(cap.synthetic):<5} {d.summary}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    cfg = _cfg(args)
    result = _build_pipeline(cfg, out=args.out).run(cfg)
    ev = result.evidence
    print(f"run_id       : {result.run_id}")
    print(f"terminal     : {result.terminal_state.value}"
          f"{' (partial)' if result.is_partial else ''}")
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
    payload = records.load(Path(args.record))
    cfg = records.config_from_record(payload)
    expected = payload["evidence_sha256"]
    result = _build_pipeline(cfg).run(cfg)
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
    for item in links:
        value = item["value"]
        shown = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)[:60]
        print(f"[{item['status']:^7}] {item['link']:<26}{item['question']:<16}{shown}")
    print()
    if missing:
        print(f"NOT TRACEABLE — {len(missing)} link(s) missing: {missing}")
        return 1
    na = [x['link'] for x in links if x['status'] == records.STATUS_NA]
    print("fully traceable" + (f"  (n/a for this run: {na})" if na else ""))
    return 0


def cmd_faultlab(args: argparse.Namespace) -> int:
    from .adapters.fake_hardware import FAILURE_CATALOG, fault_for

    names = FAILURE_CATALOG if args.failure is None else (args.failure,)
    print(f"{'failure':<24}{'kind':<24}{'retry':<7}{'terminal':<12}message")
    print("-" * 110)
    for name in names:
        fault = fault_for(name)
        print(f"{name:<24}{fault.kind.value:<24}{str(fault.retryable):<7}"
              f"{fault.kind.terminal_hint:<12}{fault.user_message}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from .service import serve

    sha, _ = _source_commit()
    serve(host=args.host, port=args.port, source_commit=sha)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tisl", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("devices", help="list execution lanes and their claim-level ceilings").set_defaults(fn=cmd_devices)

    run = sub.add_parser("run", help="run a scan on a lane")
    run.add_argument("--profile", default="rabi_time_scan")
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

    tr = sub.add_parser("trace", help="walk the ten provenance links of a recorded run")
    tr.add_argument("record")
    tr.set_defaults(fn=cmd_trace)

    fl = sub.add_parser("faultlab", help="show the failure catalogue and how each is classified")
    fl.add_argument("--failure", default=None)
    fl.set_defaults(fn=cmd_faultlab)

    sv = sub.add_parser("serve", help="run the HTTP/SSE service")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8420)
    sv.set_defaults(fn=cmd_serve)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())
