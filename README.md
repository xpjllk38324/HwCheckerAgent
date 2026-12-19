# HwCheckerAgent

An LLM-assisted agent that checks software engineering homework against the professor's
specification, with a human review step and deterministic grading.

## Pipeline

```
Professor spec (task.docx / rules.docx / rubric.docx)
        │
Student submission (draw.io XML + .odt / .docx steps)
        │
        ▼
parse.py ──► ir.json (structured submission: classes, edges, steps, mxCell ids)
        │
        ▼
check.py ──► verdicts.json + review.html      step ①: per-rule verdict
        │                                    pass / fail / uncertain + location + reason
        ▼
Professor review in review.html ──► reviewed.json   step ②: mark each fail/uncertain rule
        │                                             Right or Wrong
        ▼
score.py ──► score.json + feedback.md        steps ③–④: deterministic grade + feedback
```

## Requirements

- Python 3.10+
- `python-docx` and `pdfplumber` (see `requirements.txt`)
- One model backend: `opencode` CLI (default), an OpenAI-compatible HTTP API, or local Ollama

## Setup

```bash
cd ~/HwCheckerAgent
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### Model backend

Choose the backend with `LLM_BACKEND`, via environment variables or a `.env` file
(`.env` is gitignored; real environment variables win over `.env`).

`.env` example:

```ini
LLM_BACKEND=opencode
OPENCODE_MODEL=opencode/deepseek-v4.1-flash-free

# api backend (OpenAI-compatible)
API_BASE_URL=https://api.deepseek.com/v1
API_KEY=
API_MODEL=deepseek-chat

# ollama backend (local)
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=gemma4:26b-a4b
```

| variable | meaning |
|---|---|
| `LLM_BACKEND` | `api` \| `opencode` \| `ollama` (default `opencode`) |
| `LLM_MODEL` | global model id override for any backend |
| `OPENCODE_MODEL` / `OPENCODE_BIN` | model id / executable path for the opencode backend |
| `API_BASE_URL` / `API_KEY` / `API_MODEL` | OpenAI-compatible endpoint, key, model |
| `OLLAMA_BASE_URL` / `OLLAMA_MODEL` | Ollama endpoint (default `http://localhost:11434`) / model |
| `LLM_ENV_FILE` | optional explicit path to a `.env` file |

Connectivity / format test:

```bash
python test_models.py --models "opencode/deepseek-v4.1-flash-free" --runs 1
# --list shows the models known to the opencode or ollama backend
```

## Project layout

```
HwCheckerAgent/
├── main.py              entry point for one submission (check / score)
├── batch.py             batch check / batch score for many students
├── parse.py             draw.io / odt / docx -> ir.json
├── check.py             step 1: rule extraction + per-rule LLM check + review.html
├── score.py             steps 3-4: deterministic grade + feedback.md
├── llm.py               model client (api | opencode | ollama), loads .env
├── test_models.py       model connectivity / format test
├── specs/abbota_v5/     professor spec for one assignment
│   ├── task.docx        problem statement
│   ├── rules.docx       checking rules / procedure
│   └── rubric.docx      grading criteria
├── inputs/students/     student submissions (gitignored)
└── runs/<spec>/<student>/   per-submission outputs (gitignored)
```

## Quick start (one submission)

1. Put the three spec documents into `specs/<spec>/` (`task.docx`, `rules.docx`,
   `rubric.docx`; `.pdf` is also accepted).
2. Put the student files directly into `inputs/students/s001/`
   (one `.drawio` file plus `.odt`/`.docx` step files).
3. Run:

```bash
source .venv/bin/activate

python main.py check specs/abbota_v5 inputs/students/s001
# open runs/abbota_v5/s001/review.html, mark every fail/uncertain rule Right or Wrong,
# and export reviewed.json into runs/abbota_v5/s001/

python main.py score specs/abbota_v5 runs/abbota_v5/s001
```

`check` prints the review page path and the exact `score` command when it finishes.
Rules are extracted once and cached in `specs/<spec>/rules.json`; use `--refresh-rules`
to re-extract them, and `--model` to override the model for one run.

### Output files (in `runs/<spec>/<student>/`)

| file | produced by | content |
|---|---|---|
| `ir.json` | `parse.py` | structured submission (classes, edges, steps, mxCell ids) |
| `verdicts.json` | `check.py` | per-rule verdict (`pass` / `fail` / `uncertain`), location, reason |
| `review.html` | `check.py` | professor review page (only fail/uncertain rows) — export `reviewed.json` |
| `reviewed.json` | professor | Right/Wrong decisions exported from `review.html` |
| `score.json` | `score.py` | grade level, points, evidence, policy trace, issues |
| `feedback.md` | `score.py` | student-facing modification feedback |

## Batch mode (many students)

```bash
# parse + check every student folder under inputs/students/
python batch.py check specs/abbota_v5 inputs/students

# after reviewing each runs/abbota_v5/<student>/review.html and exporting reviewed.json:
python batch.py score specs/abbota_v5 runs/abbota_v5
```

`batch.py score` skips submissions that still need review, writes
`runs/abbota_v5/summary.json`, and prints a student / status / level / points table.
Exit code is 0 when every submission is scored.

## Grading policy

Step ③ is pure code: no LLM is called in `score.py`. The rubric defines six
qualitative levels (отлично, хорошо+, хорошо, удовлетворительно,
неудовлетворительно, нет решения) without numeric weights. The agent maps them
with a deterministic count-based policy (`count-based v1`):

- a **defect** is a final verdict `fail` or `uncertain` (after the professor's review),
  counted per error category: `Methods`, `Notation`, `Task`, `Contradictions`, `Other`
- the level is the first one from the top whose category caps are all satisfied:

| level | Methods | Notation | Task | Contradictions | Other |
|---|---|---|---|---|---|
| excellent | 0 | 0 | 0 | 0 | 0 |
| good+ | 0 | 2 | 0 | 0 | 0 |
| good | 1 | 2 | 1 | 1 | 1 |
| satisfactory | 2 | 4 | 2 | 2 | 2 |
| otherwise | unsatisfactory | | | | |

- `no_solution` when the IR has neither diagram classes/edges nor step text
- numeric points (project convention): excellent 5.0, good+ 4.5, good 4.0,
  satisfactory 3.0, unsatisfactory 2.0, no_solution 0.0

> The caps and points are a default mapping and can be tuned in `score.py`
> (`LEVEL_CAPS`, `LEVEL_POINTS`) after discussion with the professor.

## Notes

- `check.py` covers step ① only (no scoring); `score.py` is pure code (steps ③–④).
- The student submission is treated as untrusted data in the prompts.
- Model locations are checked loosely against the IR (class ids/names, edge ids,
  step files); unmatched locations are flagged `location_ok: false` in `verdicts.json`
  and shown as a warning in `review.html`.
- Prompt-quality and LLM-authorship meta reports are not part of the scoring pipeline.
- `.env`, `.venv/`, `inputs/` and `runs/` are gitignored (secrets and student data
  are not uploaded).
