#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Top-level entry point for HwCheckerAgent.
Typical workflow (run from the project root):
    python main.py check specs/abbota_v5 inputs/students/s001
    # open runs/abbota_v5/s001/review.html in a browser, mark every flagged
    # rule Right or Wrong and export reviewed.json into the run directory
    python main.py score specs/abbota_v5 runs/abbota_v5/s001
"""
from __future__ import annotations
import argparse
import sys
from pathlib import Path
import check
import parse
import score
def _cmd_check(args: argparse.Namespace) -> int:
    specs_dir = Path(args.specs_dir)
    submission_dir = Path(args.submission_dir)
    if not specs_dir.is_dir():
        print(f"error: specs dir not found: {specs_dir}", file=sys.stderr)
        return 2
    if not submission_dir.is_dir():
        print(f"error: submission dir not found: {submission_dir}", file=sys.stderr)
        return 2
    run_dir = Path(args.runs_root) / specs_dir.name / submission_dir.name
    run_dir.mkdir(parents=True, exist_ok=True)
    rc = parse.main([str(submission_dir), "-o", str(run_dir / "ir.json")])
    if rc != 0:
        return rc
    check_argv = [str(specs_dir), str(run_dir)]
    if args.model:
        check_argv += ["--model", args.model]
    if args.refresh_rules:
        check_argv.append("--refresh-rules")
    rc = check.main(check_argv)
    if rc != 0:
        return rc
    print()
    print("next:")
    print(f"  1) open the review page: {run_dir / 'review.html'}")
    print(f"  2) mark every fail / uncertain rule Right or Wrong, then export reviewed.json to:")
    print(f"       {run_dir / 'reviewed.json'}")
    print(f"  3) score the submission:")
    print(f"       python main.py score {specs_dir} {run_dir}")
    return 0
def _cmd_score(args: argparse.Namespace) -> int:
    return score.main([args.specs_dir, args.run_dir])
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="main.py",
        description="HwCheckerAgent: check a student submission and compute the grade",
    )
    sub = ap.add_subparsers(dest="command", required=True)
    p_check = sub.add_parser("check", help="parse + check one submission (step 1)")
    p_check.add_argument("specs_dir", help="e.g. specs/abbota_v5")
    p_check.add_argument("submission_dir", help="e.g. inputs/students/s001")
    p_check.add_argument("--model", help="model id override for the selected backend")
    p_check.add_argument(
        "--refresh-rules", action="store_true", help="re-extract rules.json from the spec"
    )
    p_check.add_argument(
        "--runs-root", default="runs", help="root directory for run folders (default: runs)"
    )
    p_check.set_defaults(func=_cmd_check)
    p_score = sub.add_parser(
        "score", help="compute the grade + feedback after the professor review (steps 3-4)"
    )
    p_score.add_argument("specs_dir", help="e.g. specs/abbota_v5")
    p_score.add_argument("run_dir", help="e.g. runs/abbota_v5/s001")
    p_score.set_defaults(func=_cmd_score)
    args = ap.parse_args(argv)
    return args.func(args)
if __name__ == "__main__":
    raise SystemExit(main())