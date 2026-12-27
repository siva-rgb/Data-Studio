# Architecture

Data Studio answers questions about a table by having an AI agent write Python, running that code in a sandbox with no
network, and showing the results. One codebase runs in two ways: on your own computer, or hosted on Vercel.

## Overview

```mermaid
flowchart LR
    subgraph Browser
        UI["Page<br/>HTML, CSS, plain JavaScript"]
        Key["Visitor's API key<br/>kept in this tab"]
    end
    subgraph Server["Server (FastAPI)"]
        API["server.py<br/>routes and access checks"]
        Agent["agent.py<br/>analyst agent, on agentsdk"]
        Store["store.py<br/>records and uploads"]
    end
    DB[("Hosted: PostgreSQL on Neon<br/>Local: SQLite and a folder")]
    Box["Sandbox, no network<br/>Hosted: Vercel Sandbox<br/>Local: Docker"]
    LLM["AI model service<br/>any OpenAI-compatible API"]

    Key -. "sent with each question" .-> API
    UI <--> API
    API --> Agent
    API --> Store
    Store --> DB
    API -- "read an upload" --> Box
    Agent <-- "question, code, results" --> LLM
    Agent <-- "run Python" --> Box
```

The model never runs anything itself. It asks for code to be run, and only the sandbox runs it.

## Local and hosted

| | Local | Hosted |
|---|---|---|
| Started by | `python -m studio` | `app.py`, on Vercel |
| Who can use it | This computer only | Anyone with the link, no login |
| Records and uploads | SQLite and files in `data/` | PostgreSQL, deleted after 3 days |
| Agent's code runs in | A Docker container per dataset | A new Vercel Sandbox per upload and per question |
| Model key | Settings panel, environment or `.env` | Each visitor's own, never stored on the server |
| Largest file | 100 MB | 25 MB |

## Uploading a file

1. The page splits the file into 4 MB parts, because Vercel refuses larger requests, and sends them in order.
2. The server stores the parts, then copies the file into a sandbox. The server itself never parses it.
3. Code in the sandbox reads the table and returns a profile: column types, missing values, duplicates, first charts and
   suggested questions. No AI model is involved.
4. The profile is saved and shown.

## Asking a question

```mermaid
sequenceDiagram
    participant P as Page
    participant S as Server and agent
    participant M as AI model
    participant B as Sandbox

    P->>S: Question (hosted: with the visitor's key)
    S->>M: Column summary, recent conversation, question
    loop Until the model answers, 14 turns at most
        M->>S: Python to run
        S->>B: Run it on the table
        B->>S: Printed output, charts, tables
        S-->>P: Step, chart or table, as it happens
        S->>M: Printed output and a summary of what was shown
    end
    M->>S: Answer
    S-->>P: Answer (streamed)
    S->>S: Save the message
```

- The agent has one tool, `run_python`. The table is already loaded as `df`, and variables last from step to step within
  a question.
- Progress is streamed as one JSON object per line. Pressing stop closes the stream, which ends the run.
- Before running, the code is checked for signs that it replaces the user's data with invented data. This catches the
  usual case, not every one.
- When hosted, an answer is stopped after 270 seconds, since Vercel's free plan ends a request at 300.

## The sandboxes

Each step may run for 120 seconds. Python and the analysis packages (pandas, SciPy, scikit-learn, statsmodels, Plotly)
are installed in advance, since nothing can be downloaded once user data is present.

**Hosted**, a base sandbox is prepared once with network access, before any user data exists. Every upload and question
then gets its own copy with the network blocked, deleted when the work is done.

**Locally**, a Docker container stays open for each dataset, so the next question starts at once.

## Stored data

| Table | Holds |
|---|---|
| `datasets` | File name, type and profile |
| `messages` | Questions, answers, the code behind them, charts and tables |
| `pins` | Charts and tables kept on the dashboard |
| `owners` | Which visitor each dataset belongs to (hosted) |
| `parts` | The uploaded files, in pieces (hosted) |

There is no scheduled clean-up job: each new hosted upload first deletes datasets older than 3 days. New uploads are
refused once stored files pass 600 MB in total.

## Security and privacy

- **Separate visitors.** Each browser gets a random cookie that page scripts cannot read. Only its hash is stored, and
  every request about a dataset checks the owner.
- **API keys.** When hosted, a key stays in the browser tab and goes through the server only to test it and answer
  questions. It is not saved, and the owner's key is never used for visitors.
- **Model addresses.** When hosted, they must use HTTPS and lead to the public internet, so the server cannot be pointed
  at a private network.
- **Untrusted code.** It runs only in the sandbox, without network access, so it cannot send data out.
- **Untrusted text.** Requests from other sites are refused, and the page may load only its own resources, so text hidden
  in a table cannot make it send data elsewhere.
- **What the model service sees.** Column names, sample values, recent conversation and whatever the code prints, which
  can include rows. Do not upload private data to the demo.

## Known limits

- There is no usage limit per visitor, so a busy day can use up the free Vercel allowance.
- Clearing cookies or changing browser loses access to earlier files.
- Database calls block the server while they run. This is fine for a demo, not for heavy traffic.
- Answers come from a language model, so check the shown code before relying on an important figure.

## Where things are

| Path | What it does |
|---|---|
| `app.py` | Starts the hosted studio |
| `studio/server.py` | Routes, access checks and limits |
| `studio/agent.py` | The analyst's instructions, its tool, and one run per question |
| `studio/store.py` | SQLite and PostgreSQL storage |
| `studio/settings.py` | Where the model's address and key come from |
| `studio/sandbox.py` | Docker sandboxes |
| `studio/vercel_sandbox.py` | Vercel sandboxes |
| `studio/sandbox_image/` | What runs inside a sandbox: `studio_kernel.py` and its packages |
| `studio/static/` | The page |
| `tests/` | Tests, including a stand-in for Vercel Sandbox |

`agentsdk`, which runs the agent, is the author's private package and is not in this repository.
