# Data Studio

**Try it live: https://data-studio-six.vercel.app** (a demo: bring your own API key, and do not upload private data)

Upload a CSV, TSV or Excel file and ask questions about it in plain words. An agent built on
[agentsdk](#agentsdk-is-not-included) writes and runs Python to answer, and shows interactive charts and tables.

> **agentsdk is private and not part of this repository, so the code here does not run by itself.**

How it works, with diagrams: [ARCHITECTURE.md](ARCHITECTURE.md)

## Start it

Docker Desktop must be running. The first two lines are needed once.

```
docker build -t agentsdk-demo/studio:1 studio/sandbox_image
python -m venv .venv && .venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python -m studio
```

Open http://127.0.0.1:8000 and upload a file, for example `examples/sales.csv`.

## API key

The model's address, key and name come from the first of these that has both an address and a key:

1. the Settings panel on the page (kept in memory until the server stops);
2. environment variables, or a `.env` in this folder: copy `.env.example` and fill it in;
3. the `.env` of the agent-sdk folder next door.

Settings always shows which one is in use. Any OpenAI-compatible service works.

The model decides how far answers can be trusted. Asked for monthly net revenue by region on the sample file,
`openai.gpt-4o-mini` was right 4 times in 6 (it forgot the discount twice) and
`bedrock.anthropic.claude-haiku-4-5` 4 times in 4.

## What it does

- **Data**: column types, missing values, duplicates, first charts. Made without the model.
- **Ask**: statistics, comparisons, trends, correlations, outliers, regression, clustering, forecasts. Follow-up questions
  work. The code behind each answer is shown with it.
- **Charts**: hover, zoom, hide series, switch type, see the data, download as PNG or CSV.
- **Dashboard**: pin charts and tables to keep them.

## Where data goes

Uploads, conversations and pins are stored in `data/` on this computer. The agent's code runs in a Docker
sandbox with no network. Each question sends the model service the column names, some sample values,
the recent conversation and what the agent's code prints, which can include rows.

## Hosting it on Vercel

Hosted, the studio is open to anyone with the link, with no login. Each browser gets a random cookie and sees only its own
files, which are deleted after 3 days. They are kept in PostgreSQL instead of `data/`, and the agent's code runs on Vercel
Sandbox, with no network, instead of Docker. Vercel starts it from `app.py`; `python -m studio` always runs the local one.

1. Make a free account at vercel.com, then in this folder run `npx vercel@latest login` and `npx vercel@latest link`.
2. In the project's **Storage** tab on vercel.com, add a free Neon PostgreSQL database and connect it to the project.
3. In **Settings > Environment Variables**, add the variables below. Do this before deploying: without them it does not start.
4. Run `npx vercel@latest deploy --prod` and open the address it prints.

| Variable | Value |
|---|---|
| `DATABASE_URL` | Check that connecting Neon added it. If not, copy the connection string from Neon. |
| `BASE_URL`, `DEFAULT_MODEL` | Optional: the address and model the Settings panel starts with, e.g. `https://api.groq.com/openai` and `openai/gpt-oss-120b`. |

**This is a demo.** Visitors enter their own API key in Settings. It stays in their browser tab, is sent with each question
and is not saved on the server; `MODEL_API_KEY` is not used when hosted. They should use a free service and a temporary key.
Nobody should upload private data. A visitor who clears their cookies can no longer open their files.

The first upload takes a minute or two longer, while the sandbox is prepared.
A question is stopped after 270 seconds, since Vercel's free plan ends a request at 300. `.vercelignore` keeps `.env`,
`data/` and `results/` from being uploaded.

## agentsdk is not included

The agent runs on `agentsdk`, the author's own package, which is not public. Git ignores `agentsdk/`; to run or deploy the
studio, that folder must be here. Deploy with the Vercel command line from a computer that has it: a deployment that
Vercel builds from GitHub would not have it and would fail.

## Limits

- On your own computer it answers that computer only. Hosted, there is no limit on how much one visitor may use, so a busy
  day can use up the free Vercel Sandbox allowance; uploads stop at 600 MB for all visitors together.
- 100 MB per file (25 MB when hosted), one file per conversation, first sheet of a workbook.
- Invented data is refused by a check on how the agent's code is written, which catches the usual case, not every one.
- Answers come from a language model: check the shown code before relying on an important figure.

## Tests

```
.venv\Scripts\python -m pytest tests
```

The hosted tests need a PostgreSQL database; `tests/test_hosted.py` says how to start one. Without it they are skipped.

---

# The original demos: data analyst agents

Agents built on agentsdk, used the way an outside project would use it.

All three scripts work on a generated 6,043-row sales dataset with planted facts: 43 duplicate
rows, a South-region slump in August, and headsets returned about three times as often as other
products. The true answers are computed in plain Python, so every result is graded. Agents work in
a Docker sandbox that has pandas and no network: they write their own scripts and run them.

| Script | What it shows |
|---|---|
| `analyst.py` | One agent answers five questions. Each answer is graded, with its turns, commands, tokens, cost and time. |
| `report.py` | An orchestrator plans a report from a brief. Analyst nodes share one workspace and each is checked by a critic. A writer composes the report, which is graded against the planted facts. Failed nodes are replanned while finished ones are kept. |
| `crash.py` | The analyst's process is killed mid-run. A second process finds the run on PostgreSQL, resumes it, and checks the stored record: the run completes and nothing done before the crash runs again. |

## Run it

```
docker build -t agentsdk-demo/analyst:1 .
python -m venv .venv && .venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python analyst.py --repeats 3 [--model bedrock.anthropic.claude-haiku-4-5]
.venv\Scripts\python report.py --model bedrock.anthropic.claude-haiku-4-5 --critic-model openai.gpt-4o-mini [--trace]
.venv\Scripts\python crash.py
```

The gateway settings come from a `.env` here, or else from the agent-sdk checkout next door.
`crash.py` also needs `DATABASE_URL`. Results and reports go to `results/`.

## Results so far (2026-12-24 and 25)

| Run | Outcome |
|---|---|
| `analyst.py`, gpt-4o-mini, 5 questions x 3 | 13/15 correct, $0.013. Both misses re-checked an answer they already had until `max_turns`. |
| `analyst.py`, Haiku 4.5, 5 questions x 3 | 15/15 correct, $0.29 |
| `report.py`, gpt-4o-mini throughout | Plan, critics and replan all worked, but the report stated 1 or 2 of the 5 facts: the writer invented a total. |
| `report.py`, Haiku 4.5 with a gpt-4o-mini critic | 5/5 facts, one plan version, 4 critic approvals, $0.12, 69 s |
| `crash.py`, Haiku 4.5, killed before model call 3 | Recovered by a second process: right answer, no command run twice, stored record check 0 discrepancies |

Why the critic in `report.py` runs on gpt-4o-mini when the analysts use Haiku: the critic's verdict
schema is refused by Bedrock.
