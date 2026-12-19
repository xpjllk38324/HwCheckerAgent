#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""score.py — steps ③ and ④ of the pipeline: grade and feedback after the professor's review.
Step ③ is pure code: no LLM call is made here. The grade is selected from the
professor's rubric (specs/<spec>/rubric.docx) by a deterministic, top-down cap
policy over the final verdicts (see POLICY / LEVEL_CAPS below). Step ④ is a
rendered feedback document listing the confirmed issues.
Inputs (all inside the run directory, except the spec):
    runs/<spec>/<student>/ir.json        parsed submission (detects "no solution")
    runs/<spec>/<student>/verdicts.json  model verdicts written by check.py
    runs/<spec>/<student>/reviewed.json  professor decisions exported from review.html
    specs/<spec>/rubric.docx             grading criteria (six levels)
Outputs:
    runs/<spec>/<student>/score.json     grade level, points, evidence, issues, policy trace
    runs/<spec>/<student>/feedback.md    modification feedback for the student
Usage (from the project root HwCheckerAgent):
    python score.py specs/abbota_v5 runs/abbota_v5/s001
"""
from __future__ import annotations
import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from parse import parse_docx
VERDICTS = ("pass", "fail", "uncertain")
CATEGORIES = ("Methods", "Notation", "Task", "Contradictions", "Other")
LEVELS = ("excellent", "good+", "good", "satisfactory", "unsatisfactory", "no_solution")
# Level -> label used in the professor's rubric (rubric.docx).
RUBRIC_LABEL_TO_LEVEL = {
    "отлично": "excellent",
    "хорошо+": "good+",
    "хорошо": "good",
    "удовлетворительно": "satisfactory",
    "неудовлетворительно": "unsatisfactory",
    "нет решения": "no_solution",
}
LEVEL_LABELS = {level: label for label, level in RUBRIC_LABEL_TO_LEVEL.items()}
# Default numeric mapping. The rubric itself defines only six levels, no points,
# so this is a project-level convention and can be changed in one place.
LEVEL_POINTS = {
    "excellent": 5.0,
    "good+": 4.5,
    "good": 4.0,
    "satisfactory": 3.0,
    "unsatisfactory": 2.0,
    "no_solution": 0.0,
}
# ---------------------------------------------------------------------------
# Deterministic grading policy
# ---------------------------------------------------------------------------
# The professor's rubric describes the six levels qualitatively (minor / major
# errors, no / insignificant / present contradictions, ...). To keep step ③
# strictly deterministic, a "defect" is a final verdict of fail or uncertain
# (after the professor's review), counted per error category, and the level is
# the first one from the top whose category caps are all satisfied.
POLICY_NAME = "count-based v1"
LEVEL_CAPS: tuple[tuple[str, dict[str, int]], ...] = (
    ("excellent", {"Methods": 0, "Notation": 0, "Task": 0, "Contradictions": 0, "Other": 0}),
    ("good+", {"Methods": 0, "Notation": 2, "Task": 0, "Contradictions": 0, "Other": 0}),
    ("good", {"Methods": 1, "Notation": 2, "Task": 1, "Contradictions": 1, "Other": 1}),
    ("satisfactory", {"Methods": 2, "Notation": 4, "Task": 2, "Contradictions": 2, "Other": 2}),
)
# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")
def _norm_verdict(raw: Any) -> str | None:
    value = str(raw or "").strip().lower()
    return value if value in VERDICTS else None
def _norm_category(raw: Any) -> str:
    """Map a raw rule category (English or Russian) onto the 5 policy buckets."""
    text = str(raw or "").strip().lower()
    if any(key in text for key in (
        "contradict", "consisten", "compatib",
        "против", "согласован",
    )):
        return "Contradictions"
    if any(key in text for key in (
        "notation", "syntax", "diagram form",
        "нотац", "оформлен",
    )):
        return "Notation"
    if any(key in text for key in (
        "method", "approach", "procedure",
        "метод", "подход",
    )):
        return "Methods"
    if any(key in text for key in (
        "task", "complet", "explan", "requirement",
        "задач", "требован", "полнот", "пояснен",
    )):
        return "Task"
    return "Other"
def _has_solution(ir: Any) -> bool:
    """False only when the parsed submission contains no diagram content and no step text."""
    if not isinstance(ir, dict):
        return True
    diagram = ir.get("diagram") or {}
    if isinstance(diagram, dict) and (diagram.get("classes") or diagram.get("edges")):
        return True
    for step in ir.get("steps") or []:
        if isinstance(step, dict) and any(str(p).strip() for p in (step.get("paragraphs") or [])):
            return True
    return False
def _load_rubric_text(specs_dir: Path) -> str:
    for suffix in (".docx", ".pdf"):
        path = specs_dir / f"rubric{suffix}"
        if not path.is_file():
            continue
        if suffix == ".docx":
            return "\n".join(parse_docx(path))
        try:
            import pdfplumber
        except ImportError as exc:  # optional dependency, only needed for PDF specs
            raise RuntimeError("pdfplumber is required to read rubric.pdf") from exc
        with pdfplumber.open(str(path)) as pdf:
            pages = [(page.extract_text() or "").strip() for page in pdf.pages]
        return "\n\n".join(page for page in pages if page)
    raise FileNotFoundError(f"missing rubric.docx (or rubric.pdf) in {specs_dir}")
def rubric_level_labels(rubric_text: str) -> dict[str, str]:
    """Return level -> the exact label written in the rubric, when present."""
    labels: dict[str, str] = {}
    for line in rubric_text.splitlines():
        match = re.fullmatch(r"\((.+)\)", line.strip())
        if not match:
            continue
        raw = match.group(1).strip()
        level = RUBRIC_LABEL_TO_LEVEL.get(raw.lower())
        if level:
            labels[level] = raw
    return labels
# ---------------------------------------------------------------------------
# Review merge
# ---------------------------------------------------------------------------
def apply_review(verdicts: dict, reviewed: dict | None) -> tuple[list[dict], dict, list[str]]:
    """Merge the model verdicts with the professor's decisions.
    Returns (entries, stats, warnings). Every verdicts.json rule gets a final
    verdict: the model verdict, or the corrected verdict from reviewed.json.
    """
    raw_rules = verdicts.get("rules")
    if not isinstance(raw_rules, list):
        raise ValueError("verdicts.json has no 'rules' array")
    warnings: list[str] = []
    decisions: dict[str, dict] = {}
    if reviewed is not None:
        for dec in reviewed.get("decisions") or []:
            if isinstance(dec, dict) and dec.get("rule_id"):
                decisions[str(dec["rule_id"])] = dec
        if reviewed.get("source") and verdicts.get("source") and str(reviewed["source"]) != str(verdicts["source"]):
            warnings.append(
                f"reviewed.json source {reviewed['source']!r} does not match "
                f"verdicts.json source {verdicts['source']!r}"
            )
    known = {str(r.get("rule_id")) for r in raw_rules if isinstance(r, dict)}
    for rule_id in sorted(decisions):
        if rule_id not in known:
            warnings.append(f"reviewed.json has a decision for unknown rule {rule_id}")
    entries: list[dict] = []
    stats = {"reviewed": 0, "right": 0, "wrong": 0, "unreviewed_issues": 0}
    for rule in raw_rules:
        if not isinstance(rule, dict):
            continue
        rule_id = str(rule.get("rule_id"))
        model_verdict = _norm_verdict(rule.get("verdict"))
        if model_verdict is None:
            warnings.append(f"rule {rule_id}: invalid verdict {rule.get('verdict')!r}; treated as uncertain")
            model_verdict = "uncertain"
        dec = decisions.get(rule_id)
        decision: str | None = None
        corrected: str | None = None
        final = model_verdict
        if dec is not None:
            decision = str(dec.get("decision") or "").strip().lower()
            if decision not in ("right", "wrong"):
                warnings.append(f"rule {rule_id}: invalid decision {dec.get('decision')!r} in reviewed.json; ignored")
                decision = None
            elif decision == "right":
                stats["reviewed"] += 1
                stats["right"] += 1
            else:
                stats["reviewed"] += 1
                stats["wrong"] += 1
                corrected = _norm_verdict(dec.get("corrected"))
                if corrected is None:
                    warnings.append(
                        f"rule {rule_id}: marked wrong in reviewed.json but without a valid "
                        "corrected verdict; keeping the model verdict"
                    )
                else:
                    final = corrected
        if model_verdict in ("fail", "uncertain") and decision is None:
            stats["unreviewed_issues"] += 1
            warnings.append(f"rule {rule_id}: model verdict {model_verdict} was not reviewed by the professor")
        entries.append({
            "rule_id": rule_id,
            "category": _norm_category(rule.get("category")),
            "category_raw": str(rule.get("category") or ""),
            "rule": str(rule.get("rule") or ""),
            "model_verdict": model_verdict,
            "final_verdict": final,
            "decision": decision,
            "corrected": corrected,
            "reviewed": decision in ("right", "wrong"),
            "location": str(rule.get("location") or ""),
            "location_ok": rule.get("location_ok"),
            "reason": str(rule.get("reason") or ""),
        })
    return entries, stats, warnings
# ---------------------------------------------------------------------------
# Grade estimation
# ---------------------------------------------------------------------------
def summarize(entries: list[dict]) -> dict:
    by_category = {
        category: {"pass": 0, "fail": 0, "uncertain": 0, "defects": 0, "total": 0}
        for category in CATEGORIES
    }
    for entry in entries:
        category = entry["category"]
        verdict = entry["final_verdict"]
        by_category[category][verdict] += 1
        by_category[category]["total"] += 1
        if verdict in ("fail", "uncertain"):
            by_category[category]["defects"] += 1
    return {
        "total": len(entries),
        "pass": sum(1 for e in entries if e["final_verdict"] == "pass"),
        "fail": sum(1 for e in entries if e["final_verdict"] == "fail"),
        "uncertain": sum(1 for e in entries if e["final_verdict"] == "uncertain"),
        "defects": sum(1 for e in entries if e["final_verdict"] in ("fail", "uncertain")),
        "by_category": by_category,
    }
def estimate_level(entries: list[dict], ir: Any) -> tuple[str, list[dict]]:
    """Pick the grade level top-down; return (level, policy trace)."""
    if not _has_solution(ir):
        return "no_solution", [{
            "level": "no_solution",
            "fits": True,
            "caps": None,
            "why": "the submission has no diagram classes/edges and no step text",
        }]
    defects = {category: 0 for category in CATEGORIES}
    for entry in entries:
        if entry["final_verdict"] in ("fail", "uncertain"):
            defects[entry["category"]] += 1
    trace: list[dict] = []
    for level, caps in LEVEL_CAPS:
        fits = all(defects[category] <= caps[category] for category in CATEGORIES)
        trace.append({"level": level, "fits": fits, "caps": dict(caps)})
        if fits:
            return level, trace
    return "unsatisfactory", trace
# ---------------------------------------------------------------------------
# Feedback
# ---------------------------------------------------------------------------
def _review_note(item: dict) -> str:
    decision = item.get("decision")
    if decision == "right":
        return f"Professor confirmed the model verdict ({item['model_verdict']})."
    if decision == "wrong":
        return f"Professor correction: model verdict {item['model_verdict']} -> {item['verdict']}."
    return "Not reviewed by the professor."
def render_feedback(score: dict) -> str:
    evidence = score["evidence"]
    lines: list[str] = []
    lines.append(f"# Feedback — {score['source']}")
    lines.append("")
    lines.append(f"Grade: **{score['level']}** ({score['level_label']}) — {score['points']} / 5.0")
    lines.append(f"Spec: {score['spec']} · Model: {score.get('model') or '—'}")
    lines.append(f"Scored at: {score['scored_at']}")
    lines.append("")
    lines.append(
        f"Rules: {evidence['total']} — pass {evidence['pass']}, fail {evidence['fail']}, "
        f"uncertain {evidence['uncertain']} (defects: {evidence['defects']})."
    )
    review = evidence.get("review") or {}
    if review:
        unreviewed = f", {review['unreviewed_issues']} issue(s) unreviewed" if review.get("unreviewed_issues") else ""
        lines.append(
            f"Professor review: {review['reviewed']} decision(s) — {review['right']} right, "
            f"{review['wrong']} wrong{unreviewed}."
        )
    lines.append("")
    fails = [item for item in score["issues"] if item["verdict"] == "fail"]
    uncertain = [item for item in score["issues"] if item["verdict"] == "uncertain"]
    def _issue_lines(items: list[dict]) -> list[str]:
        out: list[str] = []
        for item in items:
            out.append(f"- **{item['rule_id']} [{item['category']}]** — {item['rule']}")
            if item.get("location"):
                out.append(f"  - Location: {item['location']}")
            if item.get("reason"):
                out.append(f"  - Reason: {item['reason']}")
            out.append(f"  - {_review_note(item)}")
        return out
    lines.append(f"## Confirmed violations ({len(fails)})")
    lines.extend(_issue_lines(fails) if fails else ["None."])
    lines.append("")
    lines.append(f"## Unverified ({len(uncertain)})")
    lines.extend(_issue_lines(uncertain) if uncertain else ["None."])
    lines.append("")
    passed = score.get("passed_rules") or []
    lines.append(f"## Passed ({len(passed)})")
    lines.append(", ".join(passed) if passed else "None.")
    lines.append("")
    return "\n".join(lines)
# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Compute the grade and feedback after the professor review (steps ③–④)"
    )
    ap.add_argument("specs_dir", help="e.g. specs/abbota_v5")
    ap.add_argument("run_dir", help="run directory containing ir.json, verdicts.json and reviewed.json")
    args = ap.parse_args(argv)
    specs_dir = Path(args.specs_dir)
    run_dir = Path(args.run_dir)
    ir_path = run_dir / "ir.json"
    verdicts_path = run_dir / "verdicts.json"
    reviewed_path = run_dir / "reviewed.json"
    review_page = run_dir / "review.html"
    if not ir_path.is_file():
        print(f"error: {ir_path} not found — run parse.py first, e.g.:", file=sys.stderr)
        print(f"  python parse.py inputs/students/s001 -o {ir_path}", file=sys.stderr)
        return 2
    if not verdicts_path.is_file():
        print(f"error: {verdicts_path} not found — run check.py first, e.g.:", file=sys.stderr)
        print(f"  python check.py {specs_dir} {run_dir}", file=sys.stderr)
        return 2
    try:
        ir = json.loads(ir_path.read_text(encoding="utf-8"))
        verdicts = json.loads(verdicts_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print(f"error: invalid JSON in run directory: {exc}", file=sys.stderr)
        return 2
    if not isinstance(verdicts, dict):
        print("error: verdicts.json must contain a JSON object", file=sys.stderr)
        return 2
    reviewed: dict | None = None
    if reviewed_path.is_file():
        try:
            loaded = json.loads(reviewed_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            print(f"error: invalid JSON in {reviewed_path}: {exc}", file=sys.stderr)
            return 2
        if not isinstance(loaded, dict):
            print(f"error: {reviewed_path} must contain a JSON object", file=sys.stderr)
            return 2
        reviewed = loaded
    raw_rules = verdicts.get("rules")
    if not isinstance(raw_rules, list):
        print("error: verdicts.json has no 'rules' array", file=sys.stderr)
        return 2
    needs_review = [
        r for r in raw_rules
        if isinstance(r, dict) and _norm_verdict(r.get("verdict")) in ("fail", "uncertain")
    ]
    if reviewed is None and needs_review:
        print(
            f"error: reviewed.json not found, but {len(needs_review)} rule(s) need the professor's review — "
            "open the review page, mark every row Right or Wrong, and export reviewed.json into the run directory:",
            file=sys.stderr,
        )
        print(f"  {review_page}", file=sys.stderr)
        return 2
    try:
        rubric_text = _load_rubric_text(specs_dir)
    except (FileNotFoundError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    entries, stats, warnings = apply_review(verdicts, reviewed)
    labels = rubric_level_labels(rubric_text)
    if not labels:
        warnings.append("no level labels found in rubric.docx; using the built-in level names")
    summary = summarize(entries)
    summary["review"] = stats
    level, trace = estimate_level(entries, ir)
    issues = [
        {
            "rule_id": e["rule_id"],
            "category": e["category"],
            "rule": e["rule"],
            "verdict": e["final_verdict"],
            "model_verdict": e["model_verdict"],
            "decision": e["decision"],
            "corrected": e["corrected"],
            "reviewed": e["reviewed"],
            "location": e["location"],
            "location_ok": e["location_ok"],
            "reason": e["reason"],
        }
        for e in entries
        if e["final_verdict"] in ("fail", "uncertain")
    ]
    passed_rules = [e["rule_id"] for e in entries if e["final_verdict"] == "pass"]
    score = {
        "source": verdicts.get("source") or run_dir.name,
        "spec": verdicts.get("spec") or specs_dir.name,
        "model": verdicts.get("model"),
        "backend": verdicts.get("backend"),
        "checked_at": verdicts.get("checked_at"),
        "scored_at": _now(),
        "level": level,
        "level_label": labels.get(level, LEVEL_LABELS[level]),
        "points": LEVEL_POINTS[level],
        "policy": {
            "name": POLICY_NAME,
            "defects": "final fail + uncertain per category",
            "trace": trace,
            "points_mapping": LEVEL_POINTS,
        },
        "evidence": summary,
        "issues": issues,
        "passed_rules": passed_rules,
        "warnings": warnings,
    }
    score_path = run_dir / "score.json"
    feedback_path = run_dir / "feedback.md"
    score_path.write_text(json.dumps(score, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    feedback_path.write_text(render_feedback(score), encoding="utf-8")
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    print(f"grade: {level} ({score['level_label']}) — {score['points']} / 5.0")
    print(
        f"rules: {summary['total']} (pass {summary['pass']}, fail {summary['fail']}, "
        f"uncertain {summary['uncertain']}; defects {summary['defects']})"
    )
    print(f"score written: {score_path}")
    print(f"feedback written: {feedback_path}")
    return 0
if __name__ == "__main__":
    raise SystemExit(main())