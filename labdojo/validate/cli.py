"""Command-line interface for LabDojo Validate (`labdojo validate`).

Provides six subcommands:
  - run:     Execute a validation suite against a scheduler over python or http.
  - compare: Run or load baseline and candidate runs and emit A/B regression report.
  - replay:  Check archived evidence offline.
  - rerun:   Explicitly re-execute a trusted scheduler against verified inputs.
  - report:  Render a standalone offline HTML report from a saved JSON report.
  - serve:   Start the local REST virtual-device service with graceful shutdown.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import replace
import json
import os
from pathlib import Path
import shlex
import signal
import sys
import threading
from typing import Any

from .adapters.http_service import ValidateHTTPServer
from .adapters.server_config import ServerConfig, load_server_config
from .ci import build_ci_summary, render_ci_summary_md
from .archive import read_verified_record
from .compare import compare_runs
from .contract import (
    DIFF_CATEGORIES,
    VALIDATE_SCHEMA_VERSION,
    EXIT_INCONCLUSIVE,
    EXIT_PASS,
    RunReport,
    canonical_json,
)
from .evidence import EvidenceError
from .replay import replay_run_record, rerun_run_record
from .report_html import write_report_html
from .report_schema import load_report_json, write_report_json
from .runner import ValidationRunner


def _resolve_report_input_path(value: str) -> Path:
    p = Path(value)
    if p.is_file():
        return p.resolve()
    if p.is_dir():
        for name in ("comparison_report.json", "run_report.json"):
            cand = p / name
            if cand.is_file():
                return cand.resolve()
    raise FileNotFoundError(f"Report JSON file not found: {value}")


def _build_compare_replay_command(args: argparse.Namespace) -> str:
    parts = [
        "python -B -m labdojo validate compare",
        "--suite",
        shlex.quote(str(args.suite)),
        "--baseline",
        shlex.quote(str(args.baseline)),
        "--candidate",
        shlex.quote(str(args.candidate)),
        "--transport",
        shlex.quote(str(args.transport)),
    ]
    if args.adapter:
        parts.extend(["--adapter", shlex.quote(str(args.adapter))])
    if args.seed is not None:
        parts.extend(["--seed", str(int(args.seed))])
    if args.case:
        for cid in args.case:
            parts.extend(["--case", shlex.quote(str(cid))])
    return " ".join(parts)


def _cmd_run(args: argparse.Namespace) -> int:
    runner = ValidationRunner()
    out_dir = Path(args.out).resolve() if args.out else None

    report = runner.run(
        args.scheduler,
        suite=args.suite,
        cases=args.case,
        transport=args.transport,
        adapter=args.adapter,
        idempotency_mode=args.idempotency,
        seed=args.seed,
        out_dir=out_dir,
    )

    if args.json_out:
        write_report_json(report, Path(args.json_out))
    if out_dir is not None:
        (out_dir / "ci_summary.md").write_text(
            render_ci_summary_md(report),
            encoding="utf-8",
        )
    if args.html:
        write_report_html(report, Path(args.html))

    if args.json_stdout:
        print(
            json.dumps(report.to_dict(include_events=True), ensure_ascii=False, sort_keys=True),
            flush=True,
        )
    else:
        summary = build_ci_summary(report)
        print(
            f"[validate run] verdict={summary['verdict']} exit_code={summary['exit_code']} "
            f"passed={summary['passed_cases']}/{summary['total_cases']} "
            f"failed={summary['failed_cases']} inconclusive={summary['inconclusive_cases']} "
            f"transport={summary['transport']} scheduler={summary['scheduler_name']}",
            flush=True,
        )
    return int(report.exit_code)


def _comparison_error(
    args: argparse.Namespace, output: Path | None, errors: list[str],
) -> int:
    """Return a diagnostic, never a scored comparison with unverified inputs."""
    from html import escape

    payload = {
        "schema_version": VALIDATE_SCHEMA_VERSION, "report_kind": "comparison_error",
        "verdict": "INCONCLUSIVE", "exit_code": EXIT_INCONCLUSIVE,
        "comparability": {"comparable": False, "mismatches": errors},
        "counts": {key: 0 for key in DIFF_CATEGORIES}, "case_diffs": [],
    }
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    message = "INCONCLUSIVE\n" + "\n".join(errors) + "\n"
    if output:
        (output / "comparison_report.json").write_text(data + "\n", encoding="utf-8")
        (output / "ci_summary.md").write_text(message, encoding="utf-8")
    if args.json_out:
        path = Path(args.json_out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data + "\n", encoding="utf-8")
    if args.html:
        path = Path(args.html)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('<!doctype html><meta charset="utf-8"><title>INCONCLUSIVE</title>'
                        f'<pre>{escape(message)}</pre>', encoding="utf-8")
    if args.json_stdout:
        print(data, flush=True)
    else:
        print(message, file=sys.stderr, end="", flush=True)
    return EXIT_INCONCLUSIVE


def _cmd_compare(args: argparse.Namespace) -> int:
    out_dir = Path(args.out).resolve() if args.out else None
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)

    # Verify both saved sides before starting either live controller.
    sides = {"baseline": args.baseline, "candidate": args.candidate}
    reports: dict[str, RunReport] = {}
    errors: list[str] = []
    for role, value in sides.items():
        if Path(value).exists() or value.endswith(".json"):
            try:
                reports[role] = read_verified_record(value).report
            except EvidenceError as exc:
                errors.append(f"{role}: {exc}")
    if errors:
        return _comparison_error(args, out_dir, errors)
    for role, value in sides.items():
        if role not in reports:
            reports[role] = ValidationRunner().run(
                value, suite=args.suite, cases=args.case, transport=args.transport,
                adapter=args.adapter, idempotency_mode=args.idempotency, seed=args.seed,
                out_dir=out_dir / role if out_dir else None,
            )
    baseline_report, candidate_report = reports["baseline"], reports["candidate"]

    replay_cmd = _build_compare_replay_command(args)
    comparison = compare_runs(
        baseline_report,
        candidate_report,
        replay_command=replay_cmd,
    )

    if out_dir is not None:
        write_report_json(comparison, out_dir / "comparison_report.json")
        (out_dir / "ci_summary.md").write_text(
            render_ci_summary_md(comparison),
            encoding="utf-8",
        )
    if args.json_out:
        write_report_json(comparison, Path(args.json_out))
    if args.html:
        write_report_html(comparison, Path(args.html))

    if args.json_stdout:
        print(
            json.dumps(comparison.to_dict(include_events=True), ensure_ascii=False, sort_keys=True),
            flush=True,
        )
    else:
        summary = build_ci_summary(comparison)
        counts = summary["counts"]
        print(
            f"[validate compare] verdict={summary['verdict']} exit_code={summary['exit_code']} "
            f"comparable={summary['comparable']} regression={counts['regression']} "
            f"existing_issue={counts['existing_issue']} fixed={counts['fixed']} "
            f"unchanged_pass={counts['unchanged_pass']} incomparable={counts['incomparable']}",
            flush=True,
        )
    return int(comparison.exit_code)


def _cmd_replay(args: argparse.Namespace) -> int:
    out_dir = Path(args.out).resolve() if args.out else None
    if args.mode == "rerun":
        result = rerun_run_record(args.record, scheduler=args.scheduler, out_dir=out_dir)
    else:
        result = replay_run_record(args.record, out_dir=out_dir)

    if args.json_stdout:
        print(
            json.dumps(result.to_dict(), ensure_ascii=False, sort_keys=True),
            flush=True,
        )
    else:
        print(
            f"[validate {args.mode}] ok={result.ok} exit_code={result.exit_code} "
            f"matched={result.matched_cases}/{result.total_cases} "
            f"mismatches={len(result.mismatches)}",
            flush=True,
        )
        for item in result.mismatches:
            print(f"  - {item}", file=sys.stderr, flush=True)
    return int(result.exit_code)


def _cmd_report(args: argparse.Namespace) -> int:
    input_path = _resolve_report_input_path(args.input)
    payload = load_report_json(input_path)
    html_path = write_report_html(payload, Path(args.html))
    if args.json_stdout:
        print(
            json.dumps(
                {
                    "ok": True,
                    "input": str(input_path),
                    "html": str(html_path.resolve()),
                    "report_kind": payload.get("report_kind"),
                    "verdict": payload.get("verdict"),
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            flush=True,
        )
    else:
        print(
            f"[validate report] rendered {payload.get('report_kind')} report to {html_path}",
            flush=True,
        )
    return EXIT_PASS


def _resolve_serve_config(args: argparse.Namespace) -> ServerConfig:
    if args.config:
        cfg = load_server_config(args.config)
    else:
        cfg = ServerConfig(host="127.0.0.1", port=8765)

    updates: dict[str, Any] = {}
    if args.host is not None:
        updates["host"] = str(args.host)
    if args.port is not None:
        updates["port"] = int(args.port)
    if args.state_dir is not None:
        updates["state_dir"] = str(Path(args.state_dir).resolve())
    if args.adapter is not None:
        adapter_path = Path(args.adapter)
        if adapter_path.is_file():
            updates["adapter_config_path"] = str(adapter_path.resolve())
        else:
            updates["adapter_name"] = str(args.adapter)
    if args.idempotency is not None:
        updates["idempotency_mode"] = str(args.idempotency)
    if args.auth_token is not None:
        updates["auth_token"] = str(args.auth_token)
    if args.time_mode is not None:
        updates["time_mode"] = str(args.time_mode)

    return replace(cfg, **updates) if updates else cfg


def _cmd_serve(args: argparse.Namespace) -> int:
    cfg = _resolve_serve_config(args)
    stop_event = threading.Event()

    def _request_stop(signum: int, _frame: Any) -> None:
        _ = signum
        stop_event.set()

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _request_stop)
    signal.signal(signal.SIGTERM, _request_stop)

    server = ValidateHTTPServer(cfg)
    try:
        server.start()
        ready_payload = {
            "status": "ready",
            "host": server.host,
            "port": server.port,
            "base_url": server.base_url,
            "state_dir": str(server.state_dir),
            "adapter_name": server.engine.adapter.adapter_name,
            "idempotency_mode": server.engine.adapter.config.idempotency.mode,
            "pid": os.getpid(),
        }
        print(canonical_json(ready_payload), flush=True)

        while not stop_event.is_set():
            stop_event.wait(timeout=0.2)
    except KeyboardInterrupt:
        stop_event.set()
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)
        server.stop()

    return EXIT_PASS


def build_parser(prog: str = "labdojo validate") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="LabDojo Validate: deterministic virtual commissioning, A/B comparison, replay, HTML report, and local HTTP device service.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    # --- run ---
    p_run = sub.add_parser("run", help="Run a validation suite against a scheduler.")
    p_run.add_argument("--suite", default="validate_suite_v1", help="Suite name or TOML/JSON path.")
    p_run.add_argument("--case", action="append", default=None, help="Filter to specific case_id (repeatable).")
    p_run.add_argument("--scheduler", default="scheduler_a", help="Scheduler name or module:Class.")
    p_run.add_argument("--transport", choices=("python", "http"), default="python", help="Execution transport.")
    p_run.add_argument("--adapter", default=None, help="Adapter name or config file path.")
    p_run.add_argument(
        "--idempotency",
        choices=("none", "client_request_id", "operation_token"),
        default=None,
        help="Optional explicit idempotency policy override.",
    )
    p_run.add_argument("--seed", type=int, default=None, help="Optional explicit seed override.")
    p_run.add_argument("--out", "--out-dir", dest="out", default=None, help="Output directory for run artifacts.")
    p_run.add_argument("--json-out", dest="json_out", default=None, help="Optional explicit JSON report path.")
    p_run.add_argument("--html", "--html-out", dest="html", default=None, help="Optional HTML report output path.")
    p_run.add_argument("--json-stdout", action="store_true", help="Print full JSON report to stdout.")
    p_run.set_defaults(handler=_cmd_run)

    # --- compare ---
    p_cmp = sub.add_parser("compare", help="Compare baseline and candidate schedulers or saved run reports.")
    p_cmp.add_argument("--suite", default="validate_suite_v1", help="Suite name or TOML/JSON path.")
    p_cmp.add_argument("--case", action="append", default=None, help="Filter to specific case_id (repeatable).")
    p_cmp.add_argument("--baseline", required=True, help="Baseline scheduler name/module:Class or run_report.json path.")
    p_cmp.add_argument("--candidate", required=True, help="Candidate scheduler name/module:Class or run_report.json path.")
    p_cmp.add_argument("--transport", choices=("python", "http"), default="python", help="Execution transport.")
    p_cmp.add_argument("--adapter", default=None, help="Adapter name or config file path.")
    p_cmp.add_argument(
        "--idempotency",
        choices=("none", "client_request_id", "operation_token"),
        default=None,
        help="Optional explicit idempotency policy override.",
    )
    p_cmp.add_argument("--seed", type=int, default=None, help="Optional explicit seed override.")
    p_cmp.add_argument("--out", "--out-dir", dest="out", default=None, help="Output directory for comparison artifacts.")
    p_cmp.add_argument("--json-out", dest="json_out", default=None, help="Optional explicit JSON report path.")
    p_cmp.add_argument("--html", "--html-out", dest="html", default=None, help="Optional HTML report output path.")
    p_cmp.add_argument("--json-stdout", action="store_true", help="Print full JSON comparison report to stdout.")
    p_cmp.set_defaults(handler=_cmd_compare)

    for mode, description in (
        ("replay", "Verify archived evidence offline without running a scheduler."),
        ("rerun", "Execute a trusted scheduler again and compare against a verified record."),
    ):
        command = sub.add_parser(mode, help=description)
        command.add_argument("--record", required=True, help="Saved run_report.json or run directory.")
        command.add_argument("--out", "--out-dir", dest="out", help="Separate output directory.")
        command.add_argument("--json-stdout", action="store_true", help="Print verification result as JSON.")
        if mode == "rerun":
            command.add_argument("--scheduler", required=True,
                                 help="Trusted scheduler name or module:Class. Must match the recorded name and version.")
        command.set_defaults(handler=_cmd_replay, mode=mode)

    # --- report ---
    p_rpt = sub.add_parser("report", help="Render standalone offline HTML report from JSON report.")
    p_rpt.add_argument("--input", required=True, help="Path to run_report.json or comparison_report.json.")
    p_rpt.add_argument("--html", "--html-out", dest="html", required=True, help="Target HTML output file path.")
    p_rpt.add_argument("--json-stdout", action="store_true", help="Print JSON confirmation to stdout.")
    p_rpt.set_defaults(handler=_cmd_report)

    # --- serve ---
    p_srv = sub.add_parser("serve", help="Start the local REST virtual-device service.")
    p_srv.add_argument("--config", default=None, help="Optional ServerConfig TOML/JSON path.")
    p_srv.add_argument("--host", default=None, help="Loopback host (127.0.0.1 or localhost).")
    p_srv.add_argument("--port", type=int, default=None, help="Bind port (default: 8765; 0 picks free port).")
    p_srv.add_argument("--state-dir", default=None, help="Persistent SQLite state directory.")
    p_srv.add_argument("--adapter", default=None, help="Adapter name or config file path.")
    p_srv.add_argument(
        "--idempotency",
        choices=("none", "client_request_id", "operation_token"),
        default=None,
        help="Optional explicit idempotency policy override.",
    )
    p_srv.add_argument("--auth-token", default=None, help="Optional Bearer / X-Auth-Token value.")
    p_srv.add_argument(
        "--time-mode",
        choices=("fast_sim", "scaled_wall", "real_time"),
        default=None,
        help="Optional simulation time pacing mode.",
    )
    p_srv.set_defaults(handler=_cmd_serve)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return int(args.handler(args))
    except (FileNotFoundError, KeyError, ValueError) as exc:
        print(f"labdojo validate error: {exc}", file=sys.stderr, flush=True)
        return EXIT_INCONCLUSIVE


if __name__ == "__main__":
    sys.exit(main())
