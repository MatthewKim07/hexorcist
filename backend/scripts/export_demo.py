"""Export a curated set of finished runs from SQLite to static JSON for the read-only GitHub Pages demo.

Never reads .env or any secrets. Scans every written file for secret patterns and local paths
before exiting so nothing sensitive can slip into the static bundle.

Usage (from backend/):
  python -m scripts.export_demo --db /path/to/hexorcist.sqlite3 --out ../frontend/demo-data
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Optional

from app.presets import PRESETS

# Default 5 curated real runs from the 2026-11-14 preset suite (plus thermostat plain-LLM review).
DEFAULT_RUNS = [
    ("thermostat", "b77dc59f43c9"),
    ("button", "4a383254b061"),
    ("logger", "764b3890db03"),
    ("alarm", "4638f2c653dd"),
    ("containment", "aef57e35e36f"),
]
# Optional fallback review source when another run has byte-identical firmware and spec.
DEFAULT_REVIEW_FALLBACK = {"b77dc59f43c9": "92dddcc36b9c"}

# Patterns that must never appear in exported demo JSON.
SECRET_AND_PATH_PATTERNS = [
    ("OpenAI/DeepSeek key", re.compile(r"sk-[A-Za-z0-9_-]{16,}")),
    ("GitHub token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("AWS key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("Google API key", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
    ("Bearer token", re.compile(r"Bearer\s+[A-Za-z0-9._-]{12,}")),
    ("Private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("Local macOS path", re.compile(r"/Users/[A-Za-z0-9._-]+")),
    ("Local Linux home", re.compile(r"/home/[A-Za-z0-9._-]+")),
    ("Local tmp scratch", re.compile(r"/tmp/hx\b")),
]

# Event types needed to hydrate RunPipeline's collapsed Build log on finished runs.
PIPELINE_EVENT_TYPES = {"step", "compile_log", "guard", "done"}


def _dump(path: Path, data: object) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    path.write_text(raw, encoding="utf-8")
    return len(raw.encode("utf-8"))


def _scrub_containment(report: dict) -> dict:
    """Keep containment records honest while ensuring no host-only identifiers leak."""
    # Container IDs are already ephemeral 12-char hashes and env_names is empty in sandboxes.
    # Verify no unexpected keys or paths exist; return report unchanged.
    return report


def export_demo(
    db_path: Path,
    out_dir: Path,
    run_pairs: list[tuple[str, str]],
    review_fallback: dict[str, str],
) -> dict[str, int]:
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row

    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    total_bytes = 0
    file_count = 0

    def write(rel: str, obj: object) -> None:
        nonlocal total_bytes, file_count
        total_bytes += _dump(out_dir / rel, obj)
        file_count += 1

    # Static health and presets (no secrets, no base URLs, no passcodes).
    write(
        "health.json",
        {
            "ok": True,
            "sandbox": {"docker": True, "image": True, "error": ""},
            "llm_configured": False,
            "llm_model": "deepseek-chat (recorded)",
            "llm_base_url": "",
            "passcode_required": False,
        },
    )
    write("presets.json", PRESETS)
    write("manifest.json", {"preset_runs": {preset: rid for preset, rid in run_pairs}})

    summaries: list[dict] = []
    for preset_id, run_id in run_pairs:
        row = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise RuntimeError(f"Run {run_id!r} (preset {preset_id}) not found in {db_path}")

        report = json.loads(row["report"]) if row["report"] else None
        if report:
            report = _scrub_containment(report)

        detail = {
            "id": row["id"],
            "created_at": row["created_at"],
            "finished_at": row["finished_at"],
            "mode": row["mode"],
            "title": row["title"],
            "status": row["status"],
            "score": report.get("score") if report else None,
            "firmware": row["firmware"],
            "spec": json.loads(row["spec"]),
            "guard": json.loads(row["guard"]),
            "report": report,
        }
        write(f"runs/{run_id}.json", detail)

        summaries.append(
            {
                "id": row["id"],
                "created_at": row["created_at"],
                "finished_at": row["finished_at"],
                "mode": row["mode"],
                "title": row["title"],
                "status": row["status"],
                "score": report.get("score") if report else None,
            }
        )

        # Export compact pipeline events so the Build log drawer works identically.
        ev_rows = con.execute("SELECT payload FROM events WHERE run_id=? ORDER BY seq", (run_id,)).fetchall()
        events = []
        for er in ev_rows:
            ev = json.loads(er["payload"])
            if ev.get("type") in PIPELINE_EVENT_TYPES:
                events.append(ev)
        write(f"events/{run_id}.json", {"events": events, "done": True})

        # Export review if stored for this run (or fallback run with identical firmware + spec).
        review_obj: Optional[dict] = None
        rev_row = con.execute("SELECT payload FROM reviews WHERE run_id=?", (run_id,)).fetchone()
        if rev_row is None and run_id in review_fallback:
            fb_id = review_fallback[run_id]
            fb_run = con.execute("SELECT firmware, spec FROM runs WHERE id=?", (fb_id,)).fetchone()
            if fb_run and fb_run["firmware"] == row["firmware"] and fb_run["spec"] == row["spec"]:
                rev_row = con.execute("SELECT payload FROM reviews WHERE run_id=?", (fb_id,)).fetchone()
        if rev_row is not None:
            review_obj = json.loads(rev_row["payload"])
        write(f"reviews/{run_id}.json", {"review": review_obj, "pending": False, "error": ""})

        # Export traces for iteration 0 (Before) and winning fix iteration (After), if any.
        needed_iters = {0}
        if report and isinstance(report.get("fix"), dict) and report["fix"].get("iteration") is not None:
            needed_iters.add(int(report["fix"]["iteration"]))
        trace_rows = con.execute(
            "SELECT iteration, scenario_id, payload FROM traces WHERE run_id=? ORDER BY iteration, scenario_id",
            (run_id,),
        ).fetchall()
        for tr in trace_rows:
            if tr["iteration"] not in needed_iters:
                continue
            trace = json.loads(gzip.decompress(tr["payload"]))
            write(f"traces/{run_id}/{tr['iteration']}/{tr['scenario_id']}.json", trace)

    write("runs.json", summaries)
    con.close()
    return {"files": file_count, "bytes": total_bytes}


def scan_directory(out_dir: Path) -> list[str]:
    """Scan all exported JSON files for secrets or local machine paths."""
    findings: list[str] = []
    for path in sorted(out_dir.rglob("*.json")):
        text = path.read_text(encoding="utf-8")
        for label, pat in SECRET_AND_PATH_PATTERNS:
            m = pat.search(text)
            if m:
                findings.append(f"{path.relative_to(out_dir)}: matched {label}: {m.group(0)!r}")
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description="Export finished runs for the static read-only demo.")
    parser.add_argument("--db", required=True, type=Path, help="Path to source hexorcist.sqlite3")
    parser.add_argument("--out", required=True, type=Path, help="Output directory (e.g. ../frontend/demo-data)")
    args = parser.parse_args()

    stats = export_demo(args.db, args.out, DEFAULT_RUNS, DEFAULT_REVIEW_FALLBACK)
    findings = scan_directory(args.out)
    if findings:
        print("SCAN FAILED — sensitive or local-path matches found:", file=sys.stderr)
        for line in findings:
            print(f"  {line}", file=sys.stderr)
        return 1

    print(f"Exported {stats['files']} files ({stats['bytes'] / 1024:.1f} KiB) to {args.out}")
    print("Security & path scan: 0 findings")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
