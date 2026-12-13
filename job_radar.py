"""job-radar: pull PM roles from company job boards, score them against my CV with Claude,
and write a digest of only the roles that are new since the last run.

Usage:
    python job_radar.py            # full run
    python job_radar.py --dry-run  # fetch + filter only, no Claude calls
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import tomllib
from dataclasses import dataclass, asdict
from datetime import date
from pathlib import Path

import httpx

ROOT = Path(__file__).parent
CONFIG_PATH = ROOT / "config.toml"
CV_PATH = ROOT / "cv.md"
SEEN_PATH = ROOT / "data" / "seen.json"
DIGEST_DIR = ROOT / "digests"

MODEL = os.environ.get("JOB_RADAR_MODEL", "claude-sonnet-5-5")
MAX_DESC_CHARS = 6000  # keep prompts small; most of the signal is in the first few thousand chars


@dataclass
class Job:
    company: str
    job_id: str
    title: str
    location: str
    url: str
    description: str

    @property
    def key(self) -> str:
        return f"{self.company}:{self.job_id}"


# ---------- fetching ----------

def _strip_html(raw: str) -> str:
    text = html.unescape(raw or "")          # Greenhouse double-escapes its HTML
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)                # second pass for entities inside the HTML
    return re.sub(r"\s+", " ", text).strip()


def fetch_greenhouse(client: httpx.Client, company: str, board: str) -> list[Job]:
    r = client.get(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs", params={"content": "true"})
    r.raise_for_status()
    return [
        Job(company, str(j["id"]), j["title"], (j.get("location") or {}).get("name", ""),
            j["absolute_url"], _strip_html(j.get("content", "")))
        for j in r.json().get("jobs", [])
    ]


def fetch_lever(client: httpx.Client, company: str, board: str) -> list[Job]:
    r = client.get(f"https://api.lever.co/v0/postings/{board}", params={"mode": "json"})
    r.raise_for_status()
    return [
        Job(company, j["id"], j["text"], (j.get("categories") or {}).get("location", ""),
            j["hostedUrl"], j.get("descriptionPlain", "") + " " + j.get("additionalPlain", ""))
        for j in r.json()
    ]


def fetch_ashby(client: httpx.Client, company: str, board: str) -> list[Job]:
    r = client.get(f"https://api.ashbyhq.com/posting-api/job-board/{board}")
    r.raise_for_status()
    return [
        Job(company, j["id"], j["title"], j.get("location", ""),
            j["jobUrl"], j.get("descriptionPlain", ""))
        for j in r.json().get("jobs", [])
    ]


FETCHERS = {"greenhouse": fetch_greenhouse, "lever": fetch_lever, "ashby": fetch_ashby}


def fetch_all(companies: list[dict]) -> tuple[list[Job], list[str]]:
    jobs, errors = [], []
    with httpx.Client(timeout=30, headers={"User-Agent": "job-radar/0.1"}) as client:
        for c in companies:
            try:
                got = FETCHERS[c["ats"]](client, c["name"], c["board"])
                print(f"  {c['name']}: {len(got)} postings")
                jobs.extend(got)
            except Exception as e:  # one broken board shouldn't kill the run
                errors.append(f"{c['name']} ({c['ats']}/{c['board']}): {e}")
                print(f"  {c['name']}: FAILED — {e}", file=sys.stderr)
    return jobs, errors


# ---------- filtering ----------

def matches(job: Job, filters: dict) -> bool:
    title = job.title.lower()
    loc = job.location.lower()
    if not any(k in title for k in filters["title_include"]):
        return False
    if any(k in title for k in filters.get("title_exclude", [])):
        return False
    locs = filters.get("locations", [])
    return not locs or any(l in loc for l in locs)


def load_seen() -> set[str]:
    return set(json.loads(SEEN_PATH.read_text())) if SEEN_PATH.exists() else set()


def save_seen(seen: set[str]) -> None:
    SEEN_PATH.parent.mkdir(exist_ok=True)
    SEEN_PATH.write_text(json.dumps(sorted(seen), indent=0))


# ---------- scoring ----------

SCORE_TOOL = {
    "name": "record_fit",
    "description": "Record how well this candidate fits this job.",
    "input_schema": {
        "type": "object",
        "properties": {
            "score": {"type": "integer", "minimum": 1, "maximum": 10,
                      "description": "1 = no chance, 10 = near-perfect fit"},
            "verdict": {"type": "string", "enum": ["apply", "maybe", "skip"]},
            "why": {"type": "string", "description": "One sentence: strongest reason for the score."},
            "gaps": {"type": "array", "items": {"type": "string"},
                     "description": "Hard requirements the CV does not evidence. Empty if none."},
        },
        "required": ["score", "verdict", "why", "gaps"],
    },
}

SYSTEM = """You are a blunt hiring screener for senior product roles.
Score the candidate against the job as a real hiring manager would on a first CV pass.
Do not be generous. Years of experience, domain, and evidence of shipped work matter more than keyword overlap.
A requirement only counts as met if the CV shows evidence of it."""


def score(client, cv: str, job: Job) -> dict:
    msg = client.messages.create(
        model=MODEL,
        max_tokens=500,
        system=SYSTEM,
        tools=[SCORE_TOOL],
        tool_choice={"type": "tool", "name": "record_fit"},
        messages=[{
            "role": "user",
            "content": f"<cv>\n{cv}\n</cv>\n\n<job company=\"{job.company}\" title=\"{job.title}\" "
                       f"location=\"{job.location}\">\n{job.description[:MAX_DESC_CHARS]}\n</job>",
        }],
    )
    block = next(b for b in msg.content if b.type == "tool_use")
    return block.input


# ---------- output ----------

def write_digest(rows: list[tuple[Job, dict]], errors: list[str], scanned: int) -> Path:
    DIGEST_DIR.mkdir(exist_ok=True)
    path = DIGEST_DIR / f"{date.today().isoformat()}.md"
    rows = sorted(rows, key=lambda r: r[1]["score"], reverse=True)
    out = [f"# Job radar — {date.today():%d %b %Y}", "",
           f"Scanned {scanned} postings · {len(rows)} new matching roles scored", ""]
    for verdict in ("apply", "maybe", "skip"):
        group = [r for r in rows if r[1]["verdict"] == verdict]
        if not group:
            continue
        out += [f"## {verdict.title()} ({len(group)})", ""]
        for job, s in group:
            out.append(f"- **{s['score']}/10 · [{job.title}]({job.url})** — {job.company}, {job.location}")
            out.append(f"  - {s['why']}")
            if s["gaps"]:
                out.append(f"  - Gaps: {'; '.join(s['gaps'])}")
        out.append("")
    if errors:
        out += ["## Boards that failed", ""] + [f"- {e}" for e in errors] + [""]
    path.write_text("\n".join(out))
    return path


# ---------- main ----------

def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="fetch and filter only; no Claude calls")
    args = ap.parse_args()

    config = tomllib.loads(CONFIG_PATH.read_text())
    print("Fetching boards…")
    jobs, errors = fetch_all(config["companies"])

    seen = load_seen()
    new = [j for j in jobs if matches(j, config["filters"]) and j.key not in seen]
    print(f"{len(new)} new matching roles")

    if args.dry_run:
        for j in new:
            print(f"  - {j.company}: {j.title} ({j.location})")
        return
    if not new:
        print("Nothing new. Done.")
        return

    import anthropic  # imported here so --dry-run works without an API key
    client = anthropic.Anthropic()
    cv = CV_PATH.read_text()

    rows = []
    for j in new:
        try:
            s = score(client, cv, j)
            rows.append((j, s))
            seen.add(j.key)  # only mark seen once scored, so failures retry next run
            print(f"  {s['score']:>2}/10 {s['verdict']:<5} {j.company}: {j.title}")
        except Exception as e:
            errors.append(f"scoring {j.key}: {e}")
            print(f"  scoring failed for {j.key}: {e}", file=sys.stderr)

    save_seen(seen)
    path = write_digest(rows, errors, len(jobs))
    print(f"\nDigest → {path}")


if __name__ == "__main__":
    main()
