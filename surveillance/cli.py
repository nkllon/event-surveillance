import argparse
import logging
import sqlite3
from pathlib import Path

from rdflib.exceptions import ParserError
from rdflib.plugins.parsers.notation3 import BadSyntax

from .config import load_config
from .service import export_evidence, run_once


def main(argv=None):
    parser = argparse.ArgumentParser(prog="event-surveillance")
    sub = parser.add_subparsers(dest="action", required=True)
    validate = sub.add_parser("validate-config", help="Validate a Turtle policy")
    validate.add_argument("--config", required=True, type=Path)
    once = sub.add_parser("run-once", help="Process due sources and pending notifications")
    once.add_argument("--config", required=True, type=Path)
    once.add_argument("--state-dir", required=True, type=Path)
    once.add_argument("--analyzer", nargs=argparse.REMAINDER, metavar="COMMAND",
                      help="Optional executable and arguments. Must be the last option")
    export = sub.add_parser("export-evidence", help="Write an observations Turtle snapshot")
    export.add_argument("--state-dir", required=True, type=Path)
    export.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.action == "run-once" and args.analyzer == []:
        parser.error("--analyzer requires an executable")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        if args.action == "export-evidence":
            if args.output.resolve().is_relative_to(args.state_dir.resolve()):
                parser.error("--output must be outside --state-dir")
            export_evidence(args.state_dir, args.output)
            return 0
        config = load_config(args.config)
        if args.action == "validate-config":
            print(f"Valid policy with {len(config)} source(s)")
            return 0
        result = run_once(config, args.state_dir, analyzer=args.analyzer)
        if result.busy:
            print("Another tick owns the state directory")
        elif result.polled or result.delivered or result.failures:
            print(f"polled={result.polled} delivered={result.delivered} "
                  f"failures={result.failures} skipped={result.skipped}")
        return int(result.failures > 0)
    except (OSError, ValueError, ParserError, BadSyntax, sqlite3.Error) as error:
        logging.error("%s", error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
