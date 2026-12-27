"""A data analyst agent built on agentsdk, graded against answers we know.

It generates a sales dataset with planted facts (duplicate rows, a regional slump, a product that
gets returned a lot), computes the true answers in plain Python, then asks the agent each question.
The agent works in a Docker sandbox with pandas and no network: it writes and runs its own code.
Each answer is graded, and each run's turns, commands, tokens, cost and wall time are reported.

  python analyst.py               # every question once
  python analyst.py --repeats 3   # every question three times
  python analyst.py --only 2      # one question
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import random
import subprocess
import sys
import time
from collections import defaultdict
from dataclasses import replace
from pathlib import Path

from agentsdk import AgentSpec, RunConfig, Runner
from agentsdk.config import Settings
from agentsdk.events import EventType
from agentsdk.providers import OpenAICompatibleModelClient
from agentsdk.registry import ModelCapabilities, ModelEntry, ModelPricing, default_registry
from agentsdk.tools import ApprovalPolicy
from agentsdk.workspace import DockerProvider, WorkspaceSpec

IMAGE_TAG = "agentsdk-demo/analyst:1"  # built from ./Dockerfile
# Models the SDK has no list price for: USD per token (Haiku 4.5 list prices, as in evals/adr12).
EXTRA_PRICES = {"bedrock.anthropic.claude-haiku-4-5": {"input": "0.000001", "output": "0.000005",
                                                     "cache_read": "0.0000001", "cache_write": "0.00000125"}}
# No read_workspace_file: given it, the model reads the raw CSV into its context and resends it every turn.
TOOLS = ("run_command", "write_workspace_file")
INSTRUCTIONS = """You are a careful data analyst. The file sales.csv is in your workspace.
Columns: order_id, order_date (YYYY-MM-DD), region, product, units, unit_price, discount_pct, returned (0 or 1).
Answer the question by running Python with pandas in your workspace: write a script with
write_workspace_file and run it with run_command, e.g. argv ["python", "q.py"].
Never print the whole file: inspect it with pandas (head, info, describe, value_counts).
Look at the data before you trust it. Check your result once, with a different method if you can.
As soon as you have the answer, stop calling tools: your final reply is the answer, not a file.
Net revenue of a row = units * unit_price * (1 - discount_pct / 100).
Reply with the answer value only in "answer" (a number or a name, no units), and one sentence on how in "how"."""
OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}, "how": {"type": "string"}},
    "required": ["answer", "how"],
    "additionalProperties": False,
}

# --- the dataset, with planted facts --------------------------------------------------------------

REGIONS = ["North", "South", "East", "West"]
PRODUCTS = {"Laptop": 899.0, "Monitor": 229.0, "Keyboard": 49.0, "Mouse": 25.0,
            "Headset": 79.0, "Webcam": 59.0, "Dock": 189.0, "Chair": 319.0}


def make_dataset(seed: int = 7) -> list[dict]:
    rng = random.Random(seed)
    rows = []
    for i in range(6000):
        month = rng.randint(1, 12)
        region = rng.choices(REGIONS, weights=[1.0, 1.1, 0.9, 1.25])[0]
        if region == "South" and month == 8 and rng.random() < 0.6:  # planted: South slumps in August
            region = rng.choice(["North", "East", "West"])
        product = rng.choice(list(PRODUCTS))
        returned = rng.random() < (0.21 if product == "Headset" else 0.06)  # planted: headsets come back
        rows.append({
            "order_id": f"A{100000 + i}",
            "order_date": f"2025-{month:02d}-{rng.randint(1, 28):02d}",
            "region": region,
            "product": product,
            "units": rng.randint(1, 6),
            "unit_price": PRODUCTS[product],
            "discount_pct": rng.choice([0, 0, 0, 5, 10, 15, 20]),
            "returned": int(returned),
        })
    for _ in range(43):  # planted: exact duplicate rows, as an export glitch would leave them
        rows.insert(rng.randint(0, len(rows)), dict(rng.choice(rows)))
    return rows


def to_csv(rows: list[dict]) -> bytes:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=list(rows[0]), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode()


def net(row: dict) -> float:
    return row["units"] * row["unit_price"] * (1 - row["discount_pct"] / 100)


def truths(rows: list[dict]) -> dict[str, object]:
    """The true answers, computed from the rows without pandas, so the grader shares nothing with the agent."""
    seen, unique = set(), []
    for row in rows:
        key = tuple(row.values())
        if key not in seen:
            seen.add(key)
            unique.append(row)
    kept = [r for r in unique if not r["returned"]]
    by_region = defaultdict(float)
    for r in kept:
        by_region[r["region"]] += net(r)
    orders, back = defaultdict(int), defaultdict(int)
    for r in unique:
        orders[r["product"]] += 1
        back[r["product"]] += r["returned"]
    south = defaultdict(float)
    for r in kept:
        if r["region"] == "South":
            south[int(r["order_date"][5:7])] += net(r)
    drops = {m: south[m - 1] - south[m] for m in range(2, 13)}
    return {
        "duplicates": len(rows) - len(unique),
        "top_region": max(by_region, key=by_region.get),
        "total_net": round(sum(net(r) for r in kept), 2),
        "most_returned": max(orders, key=lambda p: back[p] / orders[p]),
        "south_drop_month": max(drops, key=drops.get),
    }


QUESTIONS = [  # (key, question, how the answer is graded)
    ("duplicates", "How many rows are exact duplicates of an earlier row?", "int"),
    ("top_region", "After removing exact duplicate rows and excluding returned orders, "
                   "which region had the highest total net revenue?", "name"),
    ("total_net", "After removing exact duplicate rows and excluding returned orders, what is the "
                  "total net revenue for 2025, to 2 decimal places?", "money"),
    ("most_returned", "After removing exact duplicate rows, which product has the highest return rate "
                      "(returned orders / all its orders)?", "name"),
    ("south_drop_month", "After removing exact duplicate rows and excluding returned orders, in which month "
                         "(1-12) did the South region's net revenue fall the most compared with the month "
                         "before? Answer with the month number.", "int"),
]


def correct(expected, answer: str | None, kind: str) -> bool:
    if answer is None:
        return False
    text = answer.strip().strip(".").replace(",", "").replace("$", "")
    try:
        if kind == "int":
            return int(float(text)) == expected
        if kind == "money":
            return abs(float(text) - expected) <= 0.01
    except ValueError:
        return False
    return text.lower() == str(expected).lower()


# --- running and measuring --------------------------------------------------------------------------

def pinned_image() -> str:
    """The image by digest, as WorkspaceSpec requires; the provider never pulls."""
    out = subprocess.run(["docker", "image", "inspect", "--format", "{{index .RepoDigests 0}}", IMAGE_TAG],
                         capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit(f"Docker is not running, or the sandbox is not built (docker build -t {IMAGE_TAG} .)")
    return out.stdout.strip()


async def ask(runner: Runner, model: str, spec: WorkspaceSpec, key: str, question: str) -> dict:
    agent = AgentSpec(id=f"analyst-{key}", instructions=INSTRUCTIONS, preferred_model=model,
                      tool_profile=TOOLS, workspace=spec,
                      max_output_tokens=4096)  # the client's default of 1024 cuts off longer scripts
    started = time.monotonic()
    result = await runner.run(agent, question, RunConfig(tenant_id="demo", project_id="analyst",
                                                         max_turns=15, output_schema=OUTPUT_SCHEMA))
    ended = [e.payload for e in result.events if e.event_type is EventType.WORKSPACE_COMMAND_ENDED]
    structured = result.structured if isinstance(result.structured, dict) else {}
    return {
        "status": result.status.value,
        "answer": structured.get("answer"),
        "how": structured.get("how"),
        "error": result.error,
        "turns": sum(e.event_type is EventType.MODEL_CALLED for e in result.events),
        "commands": len(ended),
        "failed_commands": sum(p.get("exit_code") not in (0, None) or bool(p.get("killed")) for p in ended),
        "tokens": result.usage.total_tokens,
        "cost_usd": float(result.cost_usd) if result.cost_usd is not None else None,
        "wall_s": round(time.monotonic() - started, 1),
    }


def workspace(rows: list[dict], **more) -> WorkspaceSpec:
    """The sandbox, seeded with the dataset. Commands run unapproved: no network, nothing to harm."""
    return WorkspaceSpec(image=pinned_image(), files={"sales.csv": to_csv(rows)},
                         run_command_approval=ApprovalPolicy.AUTO, **more)


def gateway(model_name: str | None = None):
    """(client, registry, model id for AgentSpec) for a gateway model, DEFAULT_MODEL by default. One client
    serves every model: each agent's `preferred_model` names the model its requests go to."""
    from dotenv import load_dotenv

    load_dotenv()  # a .env here wins; otherwise the gateway settings of the agent-sdk checkout next door
    load_dotenv(Path(__file__).resolve().parent.parent / "agent-sdk" / ".env")
    settings = Settings.from_env(load_dotfile=False)
    name = model_name or settings.default_model
    client = OpenAICompatibleModelClient(base_url=settings.base_url, api_key=settings.api_key, model=name)
    registry = default_registry()
    for extra, prices in EXTRA_PRICES.items():
        # The default registry may list the model already, unpriced, and resolve() prefers that entry:
        # so price that entry, or add one.
        known = registry.resolve(extra)
        if known is not None:
            registry.register(replace(known, capabilities=replace(known.capabilities, pricing=ModelPricing(**prices))))
        else:
            registry.register(ModelEntry(
                provider="gw", model_id=extra, model_version="unknown", adapter_version="openai/1",
                capabilities=ModelCapabilities(max_context_tokens=200_000, pricing=ModelPricing(**prices))))
    return client, registry, f"gw:{name}"


async def main(repeats: int, only: int | None, model_name: str | None) -> None:
    rows = make_dataset()
    truth = truths(rows)
    spec = workspace(rows)
    client, registry, model = gateway(model_name)
    runner = Runner({"gw": client}, workspace_provider=DockerProvider(), model_registry=registry)
    questions = [QUESTIONS[only - 1]] if only else QUESTIONS
    records = []
    try:
        for key, question, kind in questions:
            for attempt in range(1, repeats + 1):
                rec = await ask(runner, model, spec, key, question)
                rec.update(question=key, attempt=attempt, expected=truth[key],
                           correct=correct(truth[key], rec["answer"], kind))
                records.append(rec)
                mark = "PASS" if rec["correct"] else "FAIL"
                print(f"{mark} {key:<17} #{attempt} got={rec['answer']!s:<12} want={truth[key]!s:<12} "
                      f"{rec['status']}, {rec['turns']} turns, {rec['commands']} cmds "
                      f"({rec['failed_commands']} failed), {rec['tokens']} tok, "
                      f"${rec['cost_usd'] or 0:.4f}, {rec['wall_s']} s")
                if rec["error"]:
                    print(f"     error: {rec['error'][:200]}")
    finally:
        await client.aclose()

    n = len(records)
    passed = sum(r["correct"] for r in records)
    walls = sorted(r["wall_s"] for r in records)
    print(f"\n{model}: {passed}/{n} correct, {sum(r['tokens'] for r in records)} tokens, "
          f"${sum(r['cost_usd'] or 0 for r in records):.4f}, median {walls[n // 2]} s a question")
    out = Path(__file__).with_name("results") / f"run-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"model": model, "records": records}, indent=2, default=str))
    print(f"details: {out}")


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--model", help="a gateway model id; DEFAULT_MODEL by default")
    parser.add_argument("--only", type=int, choices=range(1, len(QUESTIONS) + 1))
    args = parser.parse_args()
    asyncio.run(main(args.repeats, args.only, args.model))
