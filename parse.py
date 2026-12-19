#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""parse.py — parse a student submission (drawio class diagram + odt/docx step notes)
into ir.json.
Usage (from the project root HwCheckerAgent):
    python parse.py inputs/students/s001
    python parse.py inputs/students/s001 -o runs/abbota_v5/s001/ir.json
IR structure:
{
  "source": "s001",
  "diagram": {
    "file": "...drawio",
    "classes": [
      {"id": "...", "name": "...", "title_lines": [...], "title_multiline": false,
       "attributes": [...], "operations": [...], "other_lines": [...],
       "child_cells": [{"id": "...", "lines": [...]}], "style": "..."}
    ],
    "edges": [
      {"id": "e5", "source": "user", "target": "student",
       "source_name": "...", "target_name": "...",
       "start_arrow": "none", "end_arrow": "block", "start_fill": null, "end_fill": 0,
       "label": "...", "style": "..."}
    ]
  },
  "steps": [{"file": "method_Abbota_step1.odt", "step": 1, "paragraphs": [...]}],
  "ignored": ["check.odt", "..."],
  "warnings": [...]
}
Design notes:
- Original mxCell ids, drawio file name and odt/docx file names are preserved, so
  future "location" references can point to these ids.
- Read-only: never modifies the input.
- Non-solution files (check / prompt-check / llm-check evaluation reports) are ignored.
"""
from __future__ import annotations
import argparse
import json
import re
import sys
import zipfile
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from typing import Optional
from docx import Document
# Non-solution files (names produced by the professor / evaluation tools); ignored by stem
META_STEMS = {"check", "prompt-check", "llm-check", "prompt_check", "llm_check"}
TEXT_SUFFIXES = {".odt", ".docx"}
_STEP_RE = re.compile(r"(?:step|шаг)[\s_-]*(\d+)", re.IGNORECASE)
_TEXT_NS = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
_BLOCK_TAGS = {"p", "div", "li", "tr", "table", "h1", "h2", "h3", "h4", "h5", "h6"}
# ---------------------------------------------------------------------------
# draw.io label -> text lines
# ---------------------------------------------------------------------------
class _LabelHTMLParser(HTMLParser):
    """draw.io labels are HTML fragments (<div>, <br>, &#xa;, ...).
    Extract plain text and turn block boundaries into newlines.
    """
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
    def handle_starttag(self, tag, attrs):
        if tag in _BLOCK_TAGS or tag == "br":
            self.parts.append("\n")
    def handle_endtag(self, tag):
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")
    def handle_data(self, data):
        self.parts.append(data)
def label_lines(raw: Optional[str]) -> list[str]:
    """Convert a draw.io cell value into a list of non-empty text lines."""
    if not raw:
        return []
    parser = _LabelHTMLParser()
    try:
        parser.feed(raw)
        parser.close()
        text = "".join(parser.parts)
    except Exception:  # fallback: treat as plain text when the markup is broken
        text = raw
    text = text.replace("\xa0", " ")
    return [line.strip() for line in text.splitlines() if line.strip()]
# ---------------------------------------------------------------------------
# draw.io style parsing
# ---------------------------------------------------------------------------
def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]
def _style_dict(style: Optional[str]) -> dict[str, str]:
    """Parse a style string into a dict; the unnamed shape token goes to _shape."""
    d: dict[str, str] = {}
    for part in (style or "").split(";"):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            k, v = part.split("=", 1)
            d[k.strip()] = v.strip()
        elif "_shape" not in d:
            d["_shape"] = part
    return d
def _is_class_shape(style: Optional[str]) -> bool:
    d = _style_dict(style)
    shape = (d.get("_shape") or d.get("shape") or "").lower()
    return shape in {"swimlane", "umlclass", "class"}
def _to_int_or_none(v: Optional[str]):
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None
def _classify_line(line: str) -> Optional[str]:
    s = line.strip()
    if not s:
        return None
    if "(" in s:               # parentheses -> operation
        return "operations"
    if s[0] in "-+#~":         # UML visibility prefix -> attribute
        return "attributes"
    return "other_lines"       # unclassifiable lines kept for the checking rules
def _append_body_line(cls: dict, line: str) -> None:
    key = _classify_line(line)
    if key:
        cls[key].append(line)
# ---------------------------------------------------------------------------
# Parsers for the three input file types
# ---------------------------------------------------------------------------
def parse_drawio(path: Path) -> dict:
    root = ET.parse(str(path)).getroot()
    cells = [el for el in root.iter() if _local(el.tag) == "mxCell"]
    classes: list[dict] = []
    for el in cells:
        cid = el.get("id")
        if el.get("vertex") != "1" or not _is_class_shape(el.get("style")):
            continue
        title = label_lines(el.get("value"))
        classes.append({
            "id": cid,
            "name": title[0] if title else (cid or ""),
            "title_lines": title,
            "title_multiline": len(title) > 1,
            "attributes": [],
            "operations": [],
            "other_lines": [],
            "child_cells": [],
            "style": el.get("style") or "",
        })
    class_by_id = {c["id"]: c for c in classes}
    # Extra lines inside the title cell (e.g. the sample's Тест puts attributes/operations there)
    for c in classes:
        for line in c["title_lines"][1:]:
            _append_body_line(c, line)
    # Child text cells (normally should hold attributes/operations)
    for el in cells:
        if el.get("vertex") != "1":
            continue
        parent = el.get("parent")
        cls = class_by_id.get(parent)
        if cls is None:
            continue
        lines = label_lines(el.get("value"))
        cls["child_cells"].append({"id": el.get("id"), "lines": lines})
        for line in lines:
            _append_body_line(cls, line)
    name_by_id = {c["id"]: c["name"] for c in classes}
    edges: list[dict] = []
    for el in cells:
        if el.get("edge") != "1":
            continue
        st = _style_dict(el.get("style"))
        src = el.get("source")
        tgt = el.get("target")
        edges.append({
            "id": el.get("id"),
            "source": src,
            "target": tgt,
            "source_name": name_by_id.get(src),
            "target_name": name_by_id.get(tgt),
            "start_arrow": st.get("startArrow"),
            "end_arrow": st.get("endArrow"),
            "start_fill": _to_int_or_none(st.get("startFill")),
            "end_fill": _to_int_or_none(st.get("endFill")),
            "label": "\n".join(label_lines(el.get("value"))),
            "style": el.get("style") or "",
        })
    # Top-level vertices that are not classes (e.g. note boxes) are left out of the IR
    # to keep it clean; see warnings if that ever matters.
    return {"file": path.name, "classes": classes, "edges": edges}
def _odt_inline(el) -> str:
    """Recursively extract inline text from an ODT paragraph
    (handles text:s / tab / line-break / span).
    """
    out = [el.text or ""]
    for child in el:
        tag = _local(child.tag)
        if tag == "s":
            raw = child.get(f"{{{_TEXT_NS}}}c", "1")
            try:
                n = int(raw)
            except ValueError:
                n = 1
            out.append(" " * max(1, n))
        elif tag == "tab":
            out.append("\t")
        elif tag == "line-break":
            out.append("\n")
        else:
            out.append(_odt_inline(child))
        if child.tail:
            out.append(child.tail)
    return "".join(out)
def parse_odt(path: Path) -> list[str]:
    with zipfile.ZipFile(path) as z:
        content = z.read("content.xml")
    root = ET.fromstring(content)
    paras: list[str] = []
    for el in root.iter():
        if _local(el.tag) in ("p", "h"):
            text = _odt_inline(el).strip()
            if text:
                paras.append(text)
    return paras
def parse_docx(path: Path) -> list[str]:
    doc = Document(str(path))
    paras: list[str] = []
    for p in doc.paragraphs:
        text = p.text.strip()
        if text:
            paras.append(text)
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                for p in cell.paragraphs:
                    text = p.text.strip()
                    if text:
                        paras.append(text)
    return paras
# ---------------------------------------------------------------------------
# Build the IR
# ---------------------------------------------------------------------------
def _is_meta_file(p: Path) -> bool:
    name = p.name
    if name.startswith("~$") or name.startswith(".~lock"):
        return True
    return p.stem.lower() in META_STEMS
def _step_number(stem: str) -> Optional[int]:
    m = _STEP_RE.search(stem)
    return int(m.group(1)) if m else None
def build_ir(submission_dir) -> dict:
    root = Path(submission_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"submission dir not found: {root}")
    warnings: list[str] = []
    ignored: list[str] = []
    drawio_files: list[Path] = []
    text_files: list[Path] = []
    for p in sorted(root.iterdir(), key=lambda q: q.name.lower()):
        if not p.is_file():
            continue
        suffix = p.suffix.lower()
        if _is_meta_file(p):
            ignored.append(p.name)
        elif suffix == ".drawio":
            drawio_files.append(p)
        elif suffix in TEXT_SUFFIXES:
            text_files.append(p)
    diagram = None
    if len(drawio_files) > 1:
        warnings.append(
            "multiple .drawio files, using first: "
            + ", ".join(f.name for f in drawio_files)
        )
    if drawio_files:
        diagram = parse_drawio(drawio_files[0])
    else:
        warnings.append("no .drawio file found")
    steps: list[dict] = []
    for p in text_files:
        paras = parse_odt(p) if p.suffix.lower() == ".odt" else parse_docx(p)
        steps.append({
            "file": p.name,
            "step": _step_number(p.stem),
            "paragraphs": paras,
        })
    steps.sort(key=lambda e: (e["step"] is None, e["step"] or 0, e["file"].lower()))
    if not text_files:
        warnings.append("no .odt/.docx files found")
    return {
        "source": root.name,
        "diagram": diagram,
        "steps": steps,
        "ignored": ignored,
        "warnings": warnings,
    }
# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Parse a student submission into ir.json")
    ap.add_argument("submission_dir")
    ap.add_argument("-o", "--out", help="write IR json to this path")
    args = ap.parse_args(argv)
    ir = build_ir(args.submission_dir)
    d = ir["diagram"]
    n_classes = len(d["classes"]) if d else 0
    n_edges = len(d["edges"]) if d else 0
    print(f"source: {ir['source']}")
    print(f"drawio: {d['file'] if d else '-'}")
    print(f"classes: {n_classes}  edges: {n_edges}  steps: {len(ir['steps'])}")
    if d:
        print("class names:", ", ".join(c["name"] for c in d["classes"]))
        print("edge ids:", ", ".join(str(e["id"]) for e in d["edges"]))
    for s in ir["steps"]:
        print(f"  step {s['step']}: {s['file']} ({len(s['paragraphs'])} paragraphs)")
    if ir["ignored"]:
        print("ignored:", ", ".join(ir["ignored"]))
    for w in ir["warnings"]:
        print("warning:", w, file=sys.stderr)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(ir, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print("ir written:", out_path)
    return 0
if __name__ == "__main__":
    raise SystemExit(main())