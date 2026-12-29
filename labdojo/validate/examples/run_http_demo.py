"""End-to-end HTTP-transport A/B validation demo for LabDojo Validate.

Starts the local REST virtual-device service (ValidateHTTPServer), verifies
health readiness and clean port release on shutdown, then executes SchedulerA
(compliant baseline) and SchedulerB (defective candidate) across all 15
scenarios over the HTTP client transport with zero scheduler business-code
changes. Persists JSON, Markdown, and standalone offline HTML comparison
reports and returns the real Validate exit code (0/1/2).

Usage:
    python -B -m labdojo.validate.examples.run_http_demo --out /tmp/validate_http_demo
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import http.client
import json
from pathlib import Path
import socket
import sys
import tempfile

from ..adapters.http_service import ValidateHTTPServer
from ..adapters.server_config import ServerConfig
from ..ci import build_ci_summary, render_ci_summary_md
from ..compare import compare_runs
from ..contract import (
    EXIT_INCONCLUSIVE,
    EXIT_PASS,
    EXIT_VIOLATION,
    ComparisonReport,
)
from ..report_html import write_report_html
from ..report_schema import write_report_json
from ..runner import ValidationRunner
from .run_python_demo import _print_comparison_summary


def _is_port_released(host: str, port: int) -> bool:
    """Confirm a previously bound loopback TCP port can be rebound cleanly."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
        except OSError:
            return False
    return True


def _probe_local_http_service(
    *,
    host: str,
    port: int,
    adapter: str,
) -> dict[str, object]:
    """Start ValidateHTTPServer, verify /health, stop cleanly, and confirm port release."""
    with tempfile.TemporaryDirectory(prefix="labdojo_validate_http_probe_") as td:
        cfg = ServerConfig(
            host=host,
            port=port,
            state_dir=str(Path(td) / "state"),
            adapter_name=adapter,
            time_mode="fast_sim",
        )
        server = ValidateHTTPServer(cfg)
        host = cfg.host
        bound_port = 0
        base_url = ""
        health_payload: dict[str, object] = {}
        try:
            server.start()
            bound_port = int(server.port)
            base_url = server.base_url
            conn = http.client.HTTPConnection(host, bound_port, timeout=5.0)
            try:
                conn.request("GET", "/health")
                resp = conn.getresponse()
                raw_body = resp.read().decode("utf-8")
                if resp.status == 200 and raw_body:
                    parsed = json.loads(raw_body)
                    if isinstance(parsed, dict):
                        health_payload = parsed
            finally:
                conn.close()
        finally:
            server.stop()

        port_released = _is_port_released(host, bound_port)
        return {
            "base_url": base_url,
            "bound_port": bound_port,
            "health_ok": bool(health_payload.get("ok", False)),
            "port_released": port_released,
        }


def run_http_demo(
    *,
    out_dir: Path | str,
    suite: str = "validate_suite_v1",
    cases: Sequence[str] | None = None,
    seed: int | None = None,
    adapter: str = "synthetic_enterprise",
    host: str = "127.0.0.1",
    port: int = 0,
) -> tuple[ComparisonReport, Path, Path, Path, dict[str, object]]:
    """Verify local ValidateHTTPServer lifecycle and run full HTTP A/B comparison."""
    target_dir = Path(out_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    probe_info = _probe_local_http_service(host=host, port=port, adapter=adapter)
    if not probe_info["health_ok"]:
        raise RuntimeError(f"Local ValidateHTTPServer health check failed: {probe_info}")
    if not probe_info["port_released"]:
        raise RuntimeError(
            f"Local ValidateHTTPServer port {probe_info['bound_port']} was not released cleanly on stop"
        )

    runner = ValidationRunner()
    baseline_report = runner.run(
        "scheduler_a",
        suite=suite,
        cases=cases,
        transport="http",
        adapter=adapter,
        seed=seed,
        out_dir=target_dir / "baseline",
    )
    candidate_report = runner.run(
        "scheduler_b",
        suite=suite,
        cases=cases,
        transport="http",
        adapter=adapter,
        seed=seed,
        out_dir=target_dir / "candidate",
    )

    replay_cmd = (
        f"python -B -m labdojo validate compare --baseline scheduler_a "
        f"--candidate scheduler_b --transport http --suite {suite}"
    )
    comparison = compare_runs(
        baseline_report,
        candidate_report,
        replay_command=replay_cmd,
    )

    json_path = write_report_json(comparison, target_dir / "comparison_report.json")
    html_path = write_report_html(comparison, target_dir / "comparison_report.html")
    md_path = target_dir / "ci_summary.md"
    md_path.write_text(render_ci_summary_md(comparison), encoding="utf-8")
    return comparison, json_path, html_path, md_path, probe_info


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -B -m labdojo.validate.examples.run_http_demo",
        description="Start local ValidateHTTPServer and run SchedulerA vs SchedulerB across all 15 scenarios over HTTP.",
    )
    parser.add_argument(
        "--out",
        required=True,
        help="Output directory for baseline/candidate runs, comparison_report.json, and comparison_report.html.",
    )
    parser.add_argument(
        "--suite",
        default="validate_suite_v1",
        help="Validation suite identifier or TOML/JSON path (default: validate_suite_v1).",
    )
    parser.add_argument(
        "--case",
        action="append",
        default=None,
        help="Optional case_id filter (repeatable; defaults to all 15 scenarios).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Optional deterministic seed override.",
    )
    parser.add_argument(
        "--adapter",
        default="synthetic_enterprise",
        help="Customer adapter name or config path (default: synthetic_enterprise).",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Loopback bind host for ValidateHTTPServer readiness probe (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="Bind port for ValidateHTTPServer readiness probe (default: 0 for automatic free port).",
    )
    parser.add_argument(
        "--expect-regression",
        action="store_true",
        help="Verify that the real comparison exit code is 1 (regression blocked) without swallowing unexpected exit codes.",
    )
    parser.add_argument(
        "--json-stdout",
        action="store_true",
        help="Emit compact CI summary JSON to stdout instead of human-readable text.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    comparison, json_path, html_path, md_path, probe_info = run_http_demo(
        out_dir=args.out,
        suite=args.suite,
        cases=args.case,
        seed=args.seed,
        adapter=args.adapter,
        host=args.host,
        port=args.port,
    )

    real_exit = int(comparison.exit_code)
    if args.json_stdout:
        summary = build_ci_summary(comparison)
        summary["http_service_probe"] = probe_info
        summary["comparison_report_json"] = str(json_path)
        summary["comparison_report_html"] = str(html_path)
        summary["ci_summary_md"] = str(md_path)
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True), flush=True)
    else:
        extra: list[str] = [
            (
                f"HTTP Service Probe (本地服务探活与端口释放): base_url={probe_info['base_url']} "
                f"health_ok={probe_info['health_ok']} port_released={probe_info['port_released']}"
            ),
        ]
        if args.expect_regression:
            if real_exit == EXIT_VIOLATION:
                extra.append(
                    "Expect-Regression Check (预期阻断核验): real_exit_code=1 matched expected gate block; returning real exit code 1."
                )
            else:
                extra.append(
                    f"Expect-Regression Check (预期阻断核验): UNEXPECTED real_exit_code={real_exit} (expected 1)."
                )
        _print_comparison_summary(
            comparison,
            transport_label="HTTP",
            json_path=json_path,
            html_path=html_path,
            md_path=md_path,
            extra_lines=extra,
        )

    if args.expect_regression and real_exit != EXIT_VIOLATION:
        return EXIT_INCONCLUSIVE if real_exit == EXIT_PASS else real_exit
    return real_exit


if __name__ == "__main__":
    sys.exit(main())
