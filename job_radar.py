"""job-radar: pull PM roles from company job boards, score them against my CV with Claude,
and write a digest of only the roles that are new since the last run.

Each run also reads job-application emails (inbox.py), relearns its scoring from real outcomes
(calibrate.py), and writes a tailored CV for promising roles (tailor.py).

Usage:
    python job_radar.py              # full run
    python job_radar.py --dry-run    # fetch + filter only, no Claude calls, no email
    python job_radar.py --no-inbox   # skip reading email
    python job_radar.py --no-tailor  # skip tailored CVs
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import tomllib
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel

import calibrate
import inbox
import llm
import store
import tailor

ROOT = Path(__file__).parent
CONFIG_PATH = ROOT / "config.toml"
CV_PATH = ROOT / "cv.md"
SEEN_PATH = ROOT / "data" / "seen.json"
DIGEST_DIR = ROOT / "digests"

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

class Fit(BaseModel):
    score: int   # 1 = no chance, 10 = near-perfect fit
    verdict: Literal["apply", "maybe", "skip"]
    why: str     # one sentence: strongest reason for the score
    gaps: list[str]  # hard requirements the CV does not evidence; empty if none


SYSTEM = """You are a blunt hiring screener for senior product roles.
Score the candidate against the job as a real hiring manager would on a first CV pass.
Do not be generous. Years of experience, domain, and evidence of shipped work matter more than keyword overlap.
A requirement only counts as met if the CV shows evidence of it.
Score 1 to 10: 1 = no chance, 10 = near-perfect fit. why is one sentence: the strongest reason for the score.
gaps lists hard requirements the CV does not evidence, empty if none.
If the candidate applied to this company before, weigh what happened."""


def score(cv: str, job: Job, past_apps: list[dict]) -> dict:
    past = ""
    if past_apps:
        rows = "\n".join(f"- {a['role_title'] or '(role not named)'}: {a['status']}"
                         f"{' (' + a['rejection_stage'] + ')' if a.get('rejection_stage') else ''}, first seen {a['first_seen']}"
                         for a in past_apps)
        past = f"\n\n<past_applications_at_this_company>\n{rows}\n</past_applications_at_this_company>"
    fit = llm.ask(
        Fit,
        SYSTEM + calibrate.system_addendum(),
        f"<cv>\n{cv}\n</cv>\n\n<job company=\"{job.company}\" title=\"{job.title}\" "
        f"location=\"{job.location}\">\n{job.description[:MAX_DESC_CHARS]}\n</job>{past}",
        effort="medium",
    )
    out = fit.model_dump()
    out["score"] = max(1, min(10, out["score"]))
    return out


# ---------- output ----------

EVENT_LABEL = {"application_received": "Application confirmed", "rejection": "Rejected",
               "interview_invite": "Interview invite", "offer": "Offer"}


def write_digest(rows: list[tuple[Job, dict]], errors: list[str], scanned: int,
                 events: list[dict], cal: dict | None) -> Path:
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
            for a in s.get("past_apps", []):
                out.append(f"  - Applied here before: {a['role_title'] or '(role not named)'}, {a['status']}")
            if s.get("cv_dir"):
                rel = Path(s["cv_dir"]).relative_to(ROOT)
                out.append(f"  - Tailored CV: [{rel}/cv.md](../{rel}/cv.md) · [what changed](../{rel}/changes.md)")
        out.append("")
    if events:
        out += ["## Inbox: application updates", ""]
        for e in sorted(events, key=lambda e: e["date"]):
            stage = f" ({e['stage'].replace('_', ' ')})" if e["kind"] == "rejection" and e["stage"] != "unknown" else ""
            out.append(f"- {e['date']} · {EVENT_LABEL[e['kind']]}{stage} — {e['company']}: {e['role_title'] or '(role not named)'}")
        out.append("")
    if cal:
        out += ["## Scoring recalibrated", "", f"Based on {cal['outcomes']} outcomes. {cal['summary']}", ""]
        out += [f"- {l['rule']} _(from {l['support']}: {l['evidence']})_" for l in cal["lessons"]] + [""]
    if errors:
        out += ["## Problems this run", ""] + [f"- {e}" for e in errors] + [""]
    path.write_text("\n".join(out))
    return path


# ---------- main ----------

def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="fetch and filter only; no Claude calls, no email")
    ap.add_argument("--no-inbox", action="store_true", help="don't read email this run")
    ap.add_argument("--no-tailor", action="store_true", help="don't write tailored CVs this run")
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

    history: dict = store.load(store.HISTORY, {})

    # 1. Learn from email before scoring, so this run's scores already use the latest outcomes.
    events: list[dict] = []
    inbox_cfg = config.get("inbox", {})
    if not args.no_inbox and inbox_cfg.get("accounts"):
        print("Reading application emails…")
        events, inbox_errors = inbox.sync(inbox_cfg, history)
        errors += inbox_errors
    apps = inbox.all_applications()
    cal = None
    try:
        cal = calibrate.update(apps, history, inbox_cfg.get("min_outcomes_to_calibrate", 3))
        if cal:
            print(f"Scoring recalibrated from {cal['outcomes']} outcomes")
    except Exception as e:
        errors.append(f"calibration: {e}")
        print(f"  calibration failed: {e}", file=sys.stderr)

    if not new and not events and not cal:
        print("Nothing new. Done.")
        return

    # 2. Score new roles.
    cv = CV_PATH.read_text()
    tailor_cfg = config.get("tailor", {})
    tailor_verdicts = set(tailor_cfg.get("verdicts", ["apply", "maybe"]))
    rows = []
    for j in new:
        try:
            past = inbox.past_applications_at(j.company, apps)
            s = score(cv, j, past)
            s["past_apps"] = past
            rows.append((j, s))
            seen.add(j.key)  # only mark seen once scored, so failures retry next run
            history[j.key] = {"company": j.company, "title": j.title, "location": j.location, "url": j.url,
                              "scored_on": date.today().isoformat(), "score": s["score"], "verdict": s["verdict"],
                              "why": s["why"], "gaps": s["gaps"], "desc_excerpt": j.description[:2000]}
            print(f"  {s['score']:>2}/10 {s['verdict']:<5} {j.company}: {j.title}")
        except Exception as e:
            errors.append(f"scoring {j.key}: {e}")
            print(f"  scoring failed for {j.key}: {e}", file=sys.stderr)
    save_seen(seen)
    store.save(store.HISTORY, history)

    # 3. Tailored CVs for the promising ones, skipping roles already applied to.
    if not args.no_tailor and tailor_cfg.get("enabled", True):
        for j, s in rows:
            if s["verdict"] not in tailor_verdicts:
                continue
            if any(a["role_title"] and store.title_sim(a["role_title"], j.title) >= 0.75 for a in s["past_apps"]):
                continue
            try:
                result = tailor.tailor(cv, j.company, j.title, j.description)
                d = tailor.write(result, tailor.out_dir_for(date.today().isoformat(), j.company, j.title),
                                 j.company, j.title, j.url)
                s["cv_dir"] = str(d)
                print(f"  tailored CV: {d.relative_to(ROOT)} ({len(result.accepted)} reworded, "
                      f"{len(result.rejected)} blocked, {len(result.moves)} moved)")
            except Exception as e:
                errors.append(f"tailoring {j.key}: {e}")
                print(f"  tailoring failed for {j.key}: {e}", file=sys.stderr)

    path = write_digest(rows, errors, len(jobs), events, cal)
    print(f"\nDigest → {path}")


if __name__ == "__main__":
    main()
