"""Small JSON store under data/, plus the name-matching helpers every module shares."""

from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from pathlib import Path

ROOT = Path(__file__).parent
DATA = ROOT / "data"

HISTORY = "history.json"            # every role the radar has scored, keyed by job key
APPLICATIONS = "applications.json"  # applications and their outcomes, built from the inbox
INBOX_STATE = "inbox_state.json"    # last sync date per account + ids of emails already read
CALIBRATION = "calibration.json"    # scoring lessons learned from outcomes


def load(name: str, default):
    path = DATA / name
    return json.loads(path.read_text()) if path.exists() else default


def save(name: str, obj) -> None:
    DATA.mkdir(exist_ok=True)
    tmp = DATA / f".{name}.tmp"
    tmp.write_text(json.dumps(obj, indent=1, ensure_ascii=False))
    tmp.replace(DATA / name)  # atomic, so a crash mid-write can't corrupt the store


_SUFFIXES = r"\b(inc|ltd|limited|llc|gmbh|plc|bv|ag|sa|corp|corporation|co|group|technologies|labs)\b"


def norm_company(name: str) -> str:
    s = re.sub(_SUFFIXES, " ", (name or "").lower())
    return re.sub(r"[^a-z0-9]", "", s)


def _norm_title(title: str) -> str:
    s = (title or "").lower()
    s = re.sub(r"\bsr\.?\b", "senior", s)
    s = re.sub(r"\bpm\b", "product manager", s)
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", s).split())


def title_sim(a: str, b: str) -> float:
    return SequenceMatcher(None, _norm_title(a), _norm_title(b)).ratio()


def slug(text: str, limit: int = 60) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:limit] or "role"
