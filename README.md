# job-radar

Every Sunday I check careers pages by hand for senior PM roles. This does it for me.

It pulls postings from company job boards (Greenhouse, Lever, Ashby), keeps only PM roles in my target locations, has Claude score each new one against my CV like a blunt hiring screener, and writes a markdown digest grouped into **apply / maybe / skip**. It also reads my application emails to learn from rejections, and writes a tailored CV for each promising role.

## How it works

1. **Fetch:** public job-board APIs, no scraping.
2. **Filter:** title and location rules in `config.toml`, plus a `seen.json` so I only see roles that are new since the last run.
3. **Read the inbox** (`inbox.py`): over IMAP, read-only. A local keyword filter picks out likely application emails; Claude labels each one (confirmation, interview, rejection, offer) and they're logged in `data/applications.json`, matched to roles the radar scored before.
4. **Recalibrate** (`calibrate.py`): when outcomes change, Claude compares what the radar predicted with what actually happened and rewrites a short list of scoring lessons (at most 8, each backed by at least 2 outcomes). Those lessons go into every later scoring prompt, and the digest shows them when they change.
5. **Score:** one Claude call per role, returned as structured output (score, verdict, one-line reason, gaps). The prompt includes the calibration lessons and any past applications to the same company.
6. **Tailor** (`tailor.py`): for `apply` and `maybe` roles I haven't already applied to, a copy of `cv.md` with lines reordered and reworded for the role, in `cvs/YYYY-MM-DD/<company>-<role>/`, next to a `changes.md` that lists every change.
7. **Digest:** `digests/YYYY-MM-DD.md`, sorted by score, with inbox updates, links to the tailored CVs, and calibration changes.

## How the tailored CV stays factual

Claude only proposes changes; the code decides what's allowed:

- **Locked:** name, contact details, role titles, companies, dates and education never change or move.
- **Reorder:** bullets only within the same role, and skill items only within their own line.
- **Reword:** only bullets and the summary. A rewording is thrown out if it changes any number, adds a name, tool or acronym the original line doesn't already contain, or changes length a lot. A second Claude pass, run as a strict fact-checker, then compares it with the original line alone and rejects anything stronger, broader or new.
- **Final check:** before anything is written, every locked line must be byte-identical and each group must hold exactly its original lines.

Blocked rewordings are listed in `changes.md`, so you can see what was proposed and why it was refused. Still read each CV before you send it.

## Run it

```bash
pip install -r requirements.txt
export ANTHROPIC_API_KEY=sk-ant-...
# put your CV text in cv.md
python job_radar.py --dry-run   # fetch + filter only, free
python job_radar.py             # full run
python job_radar.py --no-inbox --no-tailor   # just score
```

### Connecting email

Gmail, iCloud and Fastmail work over IMAP with an app password (turn on 2-step verification, then create an app password). Store it in the Keychain, not in a file:

```bash
security add-generic-password -s job-radar-imap-gmail -a you@gmail.com -w
```

Then uncomment the `[[inbox.accounts]]` block in `config.toml`, and test the login with `python inbox.py`. Add one block per mailbox. Outlook.com and Microsoft 365 no longer allow app-password IMAP, so they aren't supported yet.

Only emails that pass the keyword filter are sent to Claude, and only their first 4,000 characters. You can correct `data/applications.json` by hand, for example to add applications that never sent an email.

## What didn't work

<!-- Fill this in honestly. What broke, what you cut, what surprised you. -->

## Next

- 
