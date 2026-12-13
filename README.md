# job-radar

Every Sunday I check careers pages by hand for senior PM roles. This does it for me.

It pulls postings from company job boards (Greenhouse, Lever, Ashby), keeps only PM roles in my target locations, has Claude score each new one against my CV like a blunt hiring screener, and writes a markdown digest grouped into **apply / maybe / skip**.

## How it works

1. **Fetch:** public job-board APIs, no scraping.
2. **Filter:** title and location rules in `config.toml`, plus a `seen.json` so I only see roles that are new since the last run.
3. **Score:** one Claude call per role, forced into a structured `record_fit` tool call (score, verdict, one-line reason, gaps) so the output is always parseable.
4. **Digest:** `digests/YYYY-MM-DD.md`, sorted by score.

## Run it

```bash
pip install -r requirements.txt
export ANTHROPIC_API_KEY=sk-ant-...
# put your CV text in cv.md
python job_radar.py --dry-run   # fetch + filter only, free
python job_radar.py             # full run
```

## What didn't work

<!-- Fill this in honestly. What broke, what you cut, what surprised you. -->

## Next

- 
