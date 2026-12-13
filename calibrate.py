"""Learn from real outcomes: compare what the radar predicted with what happened, and keep a
short list of scoring lessons that is added to the screener's instructions on every later run."""

from __future__ import annotations

import json
from datetime import date

from pydantic import BaseModel

import llm
import store


class Lesson(BaseModel):
    rule: str
    support: int
    evidence: str


class Calibration(BaseModel):
    lessons: list[Lesson]
    summary: str


SYSTEM = """You calibrate an automated job-fit screener using one candidate's real application outcomes.
You get the screener's current lessons, and every application with a known outcome. Where the radar scored the role, you also get its score, verdict, reasoning and an excerpt of the job ad.

Write the rules the screener should follow from now on, at most 8, so its scores better predict which applications get interviews.
- Base each rule on at least 2 outcomes, unless a rejection email states the reason outright. Set support to the number of outcomes behind it, and in evidence name them briefly (company and role).
- A rejection before any interview is evidence about how the CV reads for that kind of role. A rejection after interviews is weak evidence about CV fit, so weight it lightly.
- Interviews and offers are evidence too: where the screener was too harsh, say so.
- Make rules concrete and checkable against a job ad: role type, domain, seniority, team size, required experience, location, company stage.
- Never write a rule about age, gender, nationality, ethnicity, religion, disability or any other protected characteristic.
- Revise the current lessons: keep the ones that still hold, rewrite or drop the rest. One noisy outcome should not swing the rules.
summary: two sentences on what changed and why."""


def _records(apps: list[dict], history: dict) -> list[dict]:
    out = []
    for a in apps:
        if a["status"] not in {"rejected", "interviewing", "offer"}:
            continue
        r = {"company": a["company"], "role": a["role_title"] or "(unknown)", "outcome": a["status"]}
        if a["status"] == "rejected":
            r["rejection_stage"] = a.get("rejection_stage", "unknown")
        h = history.get(a.get("job_key") or "")
        if h:
            r.update(radar_score=h["score"], radar_verdict=h["verdict"], radar_why=h["why"],
                     radar_gaps=h["gaps"], job_ad_excerpt=h.get("desc_excerpt", "")[:1500])
        out.append(r)
    return out


def current() -> dict:
    return store.load(store.CALIBRATION, {"lessons": [], "summary": "", "fingerprint": []})


def update(apps: list[dict], history: dict, min_outcomes: int = 3) -> dict | None:
    """Recalibrate if outcomes changed since last time. Returns the new calibration, or None."""
    records = _records(apps, history)
    fingerprint = sorted(f"{r['company']}|{r['role']}|{r['outcome']}" for r in records)
    cal = current()
    if len(records) < min_outcomes or fingerprint == cal.get("fingerprint"):
        return None
    user = (f"<current_lessons>\n{json.dumps(cal['lessons'], indent=1)}\n</current_lessons>\n\n"
            f"<outcomes>\n{json.dumps(records, indent=1, ensure_ascii=False)}\n</outcomes>")
    new = llm.ask(Calibration, SYSTEM, user, effort="high")
    cal = {"updated": date.today().isoformat(), "outcomes": len(records), "fingerprint": fingerprint,
           "summary": new.summary, "lessons": [l.model_dump() for l in new.lessons[:8]]}
    store.save(store.CALIBRATION, cal)
    return cal


def system_addendum() -> str:
    lessons = current()["lessons"]
    if not lessons:
        return ""
    lines = "\n".join(f"- {l['rule']} (from {l['support']} outcomes)" for l in lessons)
    return ("\n\nLessons from this candidate's real application outcomes. Apply them when scoring:\n" + lines)
