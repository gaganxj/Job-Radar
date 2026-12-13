"""Read job-application emails over IMAP and keep data/applications.json up to date.

Privacy: mail is opened read-only (BODY.PEEK, so nothing gets marked as read). Only emails
whose sender or subject passes a local keyword filter are sent to Claude, and only their
first few thousand characters.
"""

from __future__ import annotations

import email
import email.policy
import html
import imaplib
import os
import re
import subprocess
import sys
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Literal

from pydantic import BaseModel

import llm
import store

# Sender domains of applicant-tracking systems: mail from these is almost always about an application.
ATS_SENDERS = ("greenhouse", "lever.co", "ashbyhq", "workday", "smartrecruiters", "icims", "teamtailor",
               "workable", "recruitee", "personio", "bamboohr", "jobvite", "successfactors", "taleo",
               "pinpointhq", "breezy", "rippling", "dover")
SUBJECT_WORDS = ("application", "applying", "applied", "candidacy", "candidature", "your interest",
                 "interview", "next steps", "unfortunately", "update on", "offer", "position", "role at")
MAX_BODY_CHARS = 4000  # the verdict is nearly always in the first paragraphs
_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


class EmailVerdict(BaseModel):
    job_application_related: bool
    kind: Literal["application_received", "rejection", "interview_invite", "offer", "other"]
    company: str
    role_title: str
    stage: Literal["before_interview", "after_interview", "unknown"]
    evidence: str


CLASSIFY_SYSTEM = """You read one email from a job seeker's inbox and record what it says about one of their job applications.
- application_received: the company confirms it received an application the candidate submitted.
- rejection: the company clearly says it is not moving forward with the candidate. Polite holding replies are not rejections.
- interview_invite: the company invites the candidate to a call, screen, interview or assessment.
- offer: a job offer.
- other: anything else, including job alerts, newsletters, recruiter cold outreach and marketing. Set job_application_related to false for these.
company is the hiring company, never the applicant-tracking vendor (Greenhouse, Lever, Workday and so on).
role_title is the job title as the email states it; leave it empty if the email doesn't name one.
stage: for a rejection, before_interview if no interview is mentioned or implied, after_interview if it follows interviews.
evidence: the one sentence from the email that supports your label, quoted."""


# ---------- IMAP ----------

def _password(acct: dict) -> str:
    env = os.environ.get(f"JOB_RADAR_IMAP_{store.slug(acct['name']).replace('-', '_').upper()}")
    if env:
        return env
    svc = acct.get("keychain_service", f"job-radar-imap-{store.slug(acct['name'])}")
    out = subprocess.run(["security", "find-generic-password", "-s", svc, "-a", acct["user"], "-w"],
                         capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(f"no password in Keychain (service {svc}, account {acct['user']})")
    return out.stdout.strip()


def _imap_date(d: date) -> str:
    return f"{d.day:02d}-{_MONTHS[d.month - 1]}-{d.year}"  # locale-independent, unlike strftime %b


def _relevant(sender: str, subject: str) -> bool:
    sender, subject = sender.lower(), subject.lower()
    return any(s in sender for s in ATS_SENDERS) or any(w in subject for w in SUBJECT_WORDS)


def _body_text(msg) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    text = part.get_content()
    if part.get_content_type() == "text/html":
        text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
        text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"\s+", " ", text).strip()


def fetch_candidates(acct: dict, since: date, processed: set[str], limit: int) -> list[dict]:
    """Return emails since `since` that pass the local filter and haven't been processed yet."""
    found: list[dict] = []
    with imaplib.IMAP4_SSL(acct["host"], acct.get("port", 993)) as M:
        M.login(acct["user"], _password(acct))
        for folder in acct.get("folders", ["INBOX"]):
            if M.select(f'"{folder}"', readonly=True)[0] != "OK":
                print(f"  {acct['name']}: can't open folder {folder}", file=sys.stderr)
                continue
            typ, data = M.uid("search", None, "SINCE", _imap_date(since))
            uids = data[0].split() if typ == "OK" and data and data[0] else []
            for i in range(0, len(uids), 200):
                typ, resp = M.uid("fetch", b",".join(uids[i:i + 200]),
                                  "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])")
                for item in resp or []:
                    if not isinstance(item, tuple):
                        continue
                    m = re.search(rb"UID (\d+)", item[0])
                    hdr = email.message_from_bytes(item[1], policy=email.policy.default)
                    msg_id = str(hdr.get("Message-ID") or f"{acct['name']}:{folder}:{m and m.group(1).decode()}")
                    if msg_id in processed or not m:
                        continue
                    sender, subject = str(hdr.get("From", "")), str(hdr.get("Subject", ""))
                    if not _relevant(sender, subject):
                        processed.add(msg_id)  # never needs a second look
                        continue
                    found.append({"uid": m.group(1), "folder": folder, "id": msg_id, "from": sender,
                                  "subject": subject, "date": str(hdr.get("Date", ""))})
            if len(found) >= limit:
                break
        found = found[:limit]
        for f in found:  # bodies only for the shortlist
            M.select(f'"{f["folder"]}"', readonly=True)
            typ, resp = M.uid("fetch", f["uid"], "(BODY.PEEK[])")
            raw = next((x[1] for x in resp or [] if isinstance(x, tuple)), b"")
            f["body"] = _body_text(email.message_from_bytes(raw, policy=email.policy.default))[:MAX_BODY_CHARS]
    return found


# ---------- applications ledger ----------

STATUS_FOR = {"application_received": "applied", "interview_invite": "interviewing",
              "rejection": "rejected", "offer": "offer"}
CLOSED = {"rejected", "offer"}


def match_history(company: str, title: str, history: dict) -> str | None:
    """Job key of the scored role this application most likely refers to, if any."""
    c = store.norm_company(company)
    best, best_sim = None, 0.75
    for key, h in history.items():
        if store.norm_company(h["company"]) == c and title:
            sim = store.title_sim(title, h["title"])
            if sim >= best_sim:
                best, best_sim = key, sim
    return best


def _find_app(apps: list[dict], company: str, title: str) -> dict | None:
    c = store.norm_company(company)
    same = [a for a in apps if store.norm_company(a["company"]) == c]
    if title:
        scored = [(store.title_sim(title, a["role_title"]), a) for a in same if a["role_title"]]
        scored = [s for s in scored if s[0] >= 0.6]
        if scored:
            return max(scored, key=lambda s: s[0])[1]
    open_ = [a for a in same if a["status"] not in CLOSED]
    if len(open_) == 1:  # one open application at this company: the email is about it
        return open_[0]
    return None


def record(apps: list[dict], v: EmailVerdict, when: str, email_meta: dict, history: dict) -> dict:
    app = _find_app(apps, v.company, v.role_title)
    if app is None:
        app = {"id": f"{store.norm_company(v.company)}:{store.slug(v.role_title or 'unknown')}:{when}",
               "company": v.company, "role_title": v.role_title, "first_seen": when, "status": "applied",
               "job_key": match_history(v.company, v.role_title, history), "events": []}
        apps.append(app)
    if not app["role_title"] and v.role_title:
        app["role_title"] = v.role_title
        app["job_key"] = app["job_key"] or match_history(v.company, v.role_title, history)
    stage = v.stage
    if v.kind == "rejection" and stage == "unknown" and any(e["kind"] == "interview_invite" for e in app["events"]):
        stage = "after_interview"
    app["events"].append({"date": when, "kind": v.kind, "stage": stage, "subject": email_meta["subject"],
                          "evidence": v.evidence})
    new_status = STATUS_FOR[v.kind]
    if not (new_status == "applied" and app["status"] != "applied"):  # a late confirmation doesn't reopen anything
        app["status"] = new_status
    if v.kind == "rejection":
        app["rejection_stage"] = stage
    return app


def past_applications_at(company: str, apps: list[dict]) -> list[dict]:
    c = store.norm_company(company)
    return [a for a in apps if store.norm_company(a["company"]) == c]


def sync(cfg: dict, history: dict) -> tuple[list[dict], list[str]]:
    """Read new mail from every configured account. Returns (new events, errors)."""
    accounts = cfg.get("accounts", [])
    if not accounts:
        return [], []
    state = store.load(store.INBOX_STATE, {"accounts": {}, "processed": []})
    processed = set(state["processed"])
    apps = store.load(store.APPLICATIONS, [])
    events, errors = [], []
    today = date.today()
    for acct in accounts:
        last = state["accounts"].get(acct["name"], {}).get("last_sync")
        since = (date.fromisoformat(last) - timedelta(days=2)) if last else \
            today - timedelta(days=cfg.get("first_lookback_days", 180))
        try:
            found = fetch_candidates(acct, since, processed, cfg.get("max_emails_per_run", 150))
        except Exception as e:
            errors.append(f"inbox {acct['name']}: {e}")
            print(f"  {acct['name']}: FAILED — {e}", file=sys.stderr)
            continue
        print(f"  {acct['name']}: {len(found)} possible job emails since {since}")
        for f in found:
            try:
                v = llm.ask(EmailVerdict, CLASSIFY_SYSTEM,
                            f"<email>\nFrom: {f['from']}\nSubject: {f['subject']}\nDate: {f['date']}\n\n{f['body']}\n</email>",
                            effort="low", max_tokens=2000)
            except Exception as e:
                errors.append(f"classifying '{f['subject']}': {e}")
                continue  # not marked processed, so it is retried next run
            processed.add(f["id"])
            if not v.job_application_related or v.kind == "other" or not v.company.strip():
                continue
            try:
                when = parsedate_to_datetime(f["date"]).date().isoformat()
            except (TypeError, ValueError):
                when = today.isoformat()
            app = record(apps, v, when, f, history)
            events.append({"company": app["company"], "role_title": app["role_title"], "kind": v.kind,
                           "stage": app["events"][-1]["stage"], "date": when})
            print(f"    {v.kind:<20} {app['company']}: {app['role_title'] or '(role not named)'}")
        if len(found) < cfg.get("max_emails_per_run", 150):
            # Hit the cap: keep the old date so next run picks up the rest (processed ids skip repeats).
            state["accounts"][acct["name"]] = {"last_sync": today.isoformat()}
    state["processed"] = sorted(processed)
    store.save(store.INBOX_STATE, state)
    store.save(store.APPLICATIONS, apps)
    return events, errors


def all_applications() -> list[dict]:
    return store.load(store.APPLICATIONS, [])


if __name__ == "__main__":  # quick connectivity check: python inbox.py
    import tomllib
    cfg = tomllib.loads((store.ROOT / "config.toml").read_text()).get("inbox", {})
    for a in cfg.get("accounts", []):
        with imaplib.IMAP4_SSL(a["host"], a.get("port", 993)) as M:
            M.login(a["user"], _password(a))
            print(f"{a['name']}: login OK at {datetime.now():%H:%M}")
