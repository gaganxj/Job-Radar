"""Write a tailored copy of cv.md for one role without adding anything that isn't already in it.

Claude only proposes a plan. This code decides what is allowed:
  locked lines    name, contact, role titles, companies, dates, education: never change, never move.
  bullet groups   a run of consecutive bullets under one role: may be reordered among themselves,
                  and a bullet may be reworded.
  skill lines     "Label: a · b · c": lines may be reordered within their block and items within
                  a line; nothing may be added or removed.
  summary         a long prose paragraph: may be reworded.
Every rewording must pass these checks, or the original line is kept:
  1. the same numbers, in the same amounts (no new, dropped or changed metric);
  2. no capitalised name, tool or acronym the original line doesn't already contain;
  3. roughly the same length;
  4. a separate Claude pass that judges it against the original line alone and rejects
     anything stronger, broader or new.
Finally the assembled CV is checked again: every locked line is byte-identical and in place, and
each group holds exactly its original lines (or their approved rewrites).
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel

import llm
import store

BULLET_RE = re.compile(r"^(\s*[•▪◦●\-\*]\s+)(\S.*)$")
SKILL_RE = re.compile(r"^([^:•\t]{2,40}):\s*(.+·.+)$")
SUMMARY_MIN_CHARS = 200


@dataclass
class Line:
    n: int
    text: str
    kind: str            # locked | bullet | skill | summary
    group: int | None = None
    prefix: str = ""     # bullet marker and whitespace, kept exactly
    body: str = ""       # text after the marker (bullets) or the whole line


@dataclass
class ParsedCV:
    lines: list[Line]
    groups: dict[int, list[int]] = field(default_factory=dict)


def parse(cv: str) -> ParsedCV:
    out, groups = [], {}
    gid, prev_kind = 0, None
    for n, text in enumerate(cv.split("\n"), 1):
        if m := BULLET_RE.match(text):
            ln = Line(n, text, "bullet", prefix=m.group(1), body=m.group(2))
        elif SKILL_RE.match(text):
            ln = Line(n, text, "skill", body=text)
        elif len(text.strip()) >= SUMMARY_MIN_CHARS:
            ln = Line(n, text, "summary", body=text)
        else:
            ln = Line(n, text, "locked")
        if ln.kind in ("bullet", "skill"):
            if ln.kind != prev_kind:
                gid += 1
            ln.group = gid
            groups.setdefault(gid, []).append(n)
        prev_kind = ln.kind
        out.append(ln)
    return ParsedCV(out, groups)


# ---------- the plan Claude proposes ----------

class GroupOrder(BaseModel):
    group: int
    lines: list[int]


class SkillOrder(BaseModel):
    line: int
    items: list[str]


class Rewrite(BaseModel):
    line: int
    text: str
    reason: str


class TailorPlan(BaseModel):
    positioning: str
    group_orders: list[GroupOrder]
    skill_orders: list[SkillOrder]
    rewrites: list[Rewrite]


PLAN_SYSTEM = """You tailor a CV to one job ad. You may only change the order and wording of what the CV already says. You may never add a fact.

Each CV line comes tagged with its line number and what may be done to it:
- locked: leave it alone.
- bullet gN / skill gN: lines in the same group gN may be reordered among themselves. Lead each group with the lines most relevant to this job.
- skill lines may also have their "·"-separated items reordered. Return the items exactly as written, none added or removed.
- bullet and summary lines may be reworded, for these reasons only:
  * use the job ad's term for something the line already states (e.g. "customers" to "merchants" only if they were merchants),
  * move the most relevant part of the line to the front,
  * tighten the wording.
A rewording must keep every number, name, tool and claim of the original. It must not make ownership, seniority, scope or results sound bigger, and it must not add a skill, tool, domain or achievement the line doesn't state, even if it appears elsewhere in the CV.
Rewrite only lines where it clearly helps, at most 10. Leave group orders out where the current order is already best.
positioning: two sentences on the angle this version takes for the role."""


def _render_for_prompt(cv: ParsedCV) -> str:
    rows = []
    for ln in cv.lines:
        tag = ln.kind if ln.group is None else f"{ln.kind} g{ln.group}"
        rows.append(f"[L{ln.n} {tag}] {ln.text.strip()}")
    return "\n".join(rows)


# ---------- deterministic guards ----------

NUM_RE = re.compile(r"[~$€£₹]?\d[\d,.]*\s*(?:%|\+|x\b|k\b|m\b|bn\b|mn\b|million|billion|cr\b|crore|lakh)?", re.I)
CAP_RE = re.compile(r"\b[A-Z][\w&+./-]*")


def _numbers(s: str) -> Counter:
    return Counter(re.sub(r"[\s,]", "", m.group(0).lower()).rstrip(".") for m in NUM_RE.finditer(s))


def _new_capitalised(original: str, rewrite: str) -> list[str]:
    orig = original.lower()
    new = []
    for m in CAP_RE.finditer(rewrite):
        before = rewrite[:m.start()].rstrip()
        if not before or before[-1] in ".!?;:—–-(\"'":
            continue  # sentence-initial capital, not a name
        tok = m.group(0).lower().strip(".")
        if not re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", orig):  # whole word, so "AI" doesn't match "maintain"
            new.append(m.group(0))
    return new


def guard(original: str, rewrite: str) -> str | None:
    """Reason the rewrite is rejected, or None if it passes."""
    if _numbers(original) != _numbers(rewrite):
        return f"numbers differ ({sorted(_numbers(original).elements())} vs {sorted(_numbers(rewrite).elements())})"
    if new := _new_capitalised(original, rewrite):
        return f"introduces names or terms not in the original line: {', '.join(new)}"
    ratio = len(rewrite) / max(len(original), 1)
    if not 0.6 <= ratio <= 1.4:
        return f"length changed too much ({ratio:.0%} of original)"
    return None


class Check(BaseModel):
    line: int
    faithful: bool
    problem: str


class Checks(BaseModel):
    checks: list[Check]


VERIFY_SYSTEM = """You are a strict fact-checker for CV edits. For each pair, decide whether the REWRITE says anything that the ORIGINAL line does not.
A rewrite is faithful only if every claim in it is stated in, or necessarily implied by, the ORIGINAL line alone: actions, ownership ("led" vs "contributed to"), seniority, team or scope, scale, results, tools, technologies, domains, customers and timeframes.
Swapping a word for a true synonym is fine. A stronger verb, a broader scope, a new skill or tool, or a new domain is not faithful, even if it seems likely to be true.
If unsure, mark it not faithful. In problem, name the unsupported claim, or leave it empty."""


# ---------- assembly ----------

@dataclass
class Result:
    text: str
    positioning: str
    moves: list[str]
    accepted: list[tuple[str, str]]
    rejected: list[tuple[str, str, str]]


def tailor(cv_text: str, company: str, title: str, job_desc: str) -> Result:
    cv = parse(cv_text)
    by_n = {ln.n: ln for ln in cv.lines}
    plan = llm.ask(TailorPlan, PLAN_SYSTEM,
                   f"<cv>\n{_render_for_prompt(cv)}\n</cv>\n\n<job company=\"{company}\" title=\"{title}\">\n{job_desc}\n</job>",
                   effort="high")

    # 1. rewrites: deterministic guard, then the fact-check pass
    accepted: dict[int, str] = {}
    rejected: list[tuple[str, str, str]] = []
    pending: list[Rewrite] = []
    for rw in plan.rewrites:
        ln = by_n.get(rw.line)
        text = rw.text.strip()
        if ln is None or ln.kind not in ("bullet", "summary") or rw.line in accepted:
            continue
        original = ln.body.strip()
        if text == original:
            continue
        if why := guard(original, text):
            rejected.append((original, text, why))
        else:
            pending.append(Rewrite(line=rw.line, text=text, reason=rw.reason))
    if pending:
        pairs = "\n\n".join(f"<pair line=\"{p.line}\">\nORIGINAL: {by_n[p.line].body.strip()}\nREWRITE: {p.text}\n</pair>"
                            for p in pending)
        verdicts = {c.line: c for c in llm.ask(Checks, VERIFY_SYSTEM, pairs, effort="high").checks}
        for p in pending:
            c = verdicts.get(p.line)
            if c and c.faithful:
                accepted[p.line] = p.text
            else:
                rejected.append((by_n[p.line].body.strip(), p.text,
                                 f"fact-check: {c.problem if c else 'no verdict returned'}"))

    # 2. skill item orders: must be an exact permutation
    skill_items: dict[int, str] = {}
    for so in plan.skill_orders:
        ln = by_n.get(so.line)
        if ln is None or ln.kind != "skill":
            continue
        label, items = SKILL_RE.match(ln.text).groups()
        orig_items = [i.strip() for i in items.split("·")]
        new_items = [i.strip() for i in so.items]
        if Counter(orig_items) == Counter(new_items) and orig_items != new_items:
            sep = " · " if " · " in items else "·"
            skill_items[so.line] = f"{label}: {sep.join(new_items)}"

    # 3. group orders: must be an exact permutation of the group's lines
    order: dict[int, list[int]] = {g: list(ns) for g, ns in cv.groups.items()}
    moves: list[str] = []
    for go in plan.group_orders:
        if go.group in order and sorted(go.lines) == sorted(cv.groups[go.group]) and go.lines != cv.groups[go.group]:
            order[go.group] = go.lines
            for new_pos, n in enumerate(go.lines):
                old_pos = cv.groups[go.group].index(n)
                if old_pos != new_pos:
                    moves.append(f"g{go.group}: \"{by_n[n].body.strip()[:70]}…\" moved {old_pos + 1} → {new_pos + 1}")

    def render(n: int) -> str:
        ln = by_n[n]
        if ln.kind == "bullet":
            return ln.prefix + accepted.get(n, ln.body)
        if ln.kind == "skill":
            return skill_items.get(n, ln.text)
        if ln.kind == "summary" and n in accepted:
            lead = ln.text[:len(ln.text) - len(ln.text.lstrip())]
            return lead + accepted[n]
        return ln.text

    out: list[str] = []
    for ln in cv.lines:
        if ln.group is None:
            out.append(render(ln.n))
        else:
            pos = cv.groups[ln.group].index(ln.n)
            out.append(render(order[ln.group][pos]))

    _assert_invariants(cv, out, accepted, skill_items)
    return Result("\n".join(out), plan.positioning, moves,
                  [(by_n[n].body.strip(), t) for n, t in accepted.items()], rejected)


def _assert_invariants(cv: ParsedCV, out: list[str], accepted: dict[int, str], skill_items: dict[int, str]) -> None:
    """Last line of defence: anything structurally off aborts instead of writing a CV."""
    assert len(out) == len(cv.lines), "line count changed"
    for i, ln in enumerate(cv.lines):
        if ln.group is None and ln.n not in accepted:
            assert out[i] == ln.text, f"locked line {ln.n} changed"
    for g, ns in cv.groups.items():
        allowed = Counter()
        for n in ns:
            ln = cv.lines[n - 1]
            if ln.kind == "bullet":
                allowed[ln.prefix + accepted.get(n, ln.body)] += 1
            else:
                allowed[skill_items.get(n, ln.text)] += 1
        got = Counter(out[n - 1] for n in ns)
        assert got == allowed, f"group g{g} gained or lost a line"


def write(result: Result, out_dir: Path, company: str, title: str, url: str) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "cv.md").write_text(result.text)
    notes = [f"# Tailored CV: {title} at {company}", "", f"Role: {url}", "",
             f"**Positioning:** {result.positioning}", "",
             "Only the order and wording of existing lines changed; nothing was added. Review before sending.", ""]
    notes += ["## Reordered", ""] + ([f"- {m}" for m in result.moves] or ["- nothing"]) + [""]
    notes += ["## Reworded (passed all checks)", ""]
    for before, after in result.accepted:
        notes += [f"- **Was:** {before}", f"  **Now:** {after}"]
    if not result.accepted:
        notes.append("- nothing")
    notes += ["", "## Rewordings blocked", ""]
    for before, after, why in result.rejected:
        notes += [f"- **Original:** {before}", f"  **Proposed:** {after}", f"  **Blocked because:** {why}"]
    if not result.rejected:
        notes.append("- none")
    (out_dir / "changes.md").write_text("\n".join(notes) + "\n")
    return out_dir


def out_dir_for(day: str, company: str, title: str) -> Path:
    return store.ROOT / "cvs" / day / f"{store.slug(company, 30)}-{store.slug(title, 50)}"
