"""Command line for the virtual lab."""

import argparse
from importlib import import_module
import sys


COMMANDS = {
    "transfer": "simulator.transfer_station",
    "workcell": "simulator.run_workcell",
    "calibrate": "calibration.reader",
    "panel": "interfaces.serve_panel",
    "eval": "evalkit.cli",
    "validate": "validate.cli",
    "train": "train.cli",
    "data": "train.data_cli",
    "check": "tests.__main__",
}


def _run_project(argv, prog, commands):
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Run local experiments, custom evaluations, training, the 3D panel and installation checks.",
    )
    parser.add_argument("command", choices=commands, help="run a command with --help for its options")
    options = parser.parse_args(argv[:1])
    original = sys.argv
    sys.argv = [f"{parser.prog} {options.command}", *argv[1:]]
    try:
        return import_module(f"{__package__}.{commands[options.command]}").main()
    finally:
        sys.argv = original


def main(argv=None):
    args = sys.argv[1:] if argv is None else list(argv)
    if args and args[0] in {"-V", "--version"}:
        from labdojo import __version__
        print(f"LabDojo {__version__} Research Preview")
        return 0
    commands = {**COMMANDS, "serve": "cli.server"}
    if not args or args[0] in {"--help", "-h"}:
        parser = argparse.ArgumentParser(
            prog="labdojo",
            usage="labdojo [--json] [--session NAME] COMMAND [OPTIONS]",
            description="LabDojo Research Preview. Run a workflow, train a policy or evaluate an agent.",
            epilog=("Use labdojo start to create a local lab, labdojo list to explore it, and labdojo stop to close it. "
                    "Use --session NAME for independent labs. Use a host-assigned connection directly. "
                    "Use --version for the release. Commands: " + ", ".join(commands) + ". "
                    "Use labdojo eval --help to author and verify tasks. "
                    "Use labdojo validate --help to compare schedulers with synthetic empty carriers. "
                    "Use labdojo data --help to prepare verified demonstrations and training splits. "
                    "Use labdojo train --help to collect trajectories, verify them or fit a policy. "
                    "In a connected lab, use 'labdojo task' or 'labdojo lab path --carrier P1 --to clariostar_2'. "
                    "Use 'labdojo describe DEVICE --available' for enabled device commands "
                    "and 'labdojo help describe --available' for help on this query."),
        )
        parser.print_help()
        return 0
    # The argument-free transfer demo and its format catalogue predate session transfers.
    if args[0] == "transfer" and args[1:2] in (["--help"], ["-h"]):
        print("Connected session: labdojo transfer PLATE --to DEVICE|PORT")
        print("Preview a route with labdojo lab path --carrier P1 --to clariostar_2.")
        print("Without a plate argument, transfer runs the standalone demo.\n")
    plate_command = args[0] == "transfer" and len(args) > 1 and args[1] not in {"--formats", "--help", "-h"}
    if args[0] in commands and not plate_command:
        return _run_project(args, "labdojo", commands)
    from labdojo.local_session import main as session_main

    return session_main(args)


if __name__ == "__main__":
    sys.exit(main())
