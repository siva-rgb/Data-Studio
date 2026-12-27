"""A multi-step analysis report: an orchestrator plans it, analysts compute it, a critic checks it.

The orchestrator is given a brief, not a plan: it writes the plan itself. Analyst nodes share one
plan workspace (the sandbox with sales.csv and pandas) and each answer with the code they ran and
what it printed. Each analyst node carries a critic criterion, so the gate calls a critic on it;
the critic has no tools (DECISION-2cec3b61) and judges only the answer, code and output it is shown.
A writer turns the analysts' answers into the report. The report is graded against the planted facts.

  python report.py
  python report.py --model bedrock.anthropic.claude-haiku-4-5
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from pathlib import Path

from agentsdk import AgentSpec, BudgetPolicy, ContextPolicy, GatePolicy, Message, Orchestrator, Role, RunConfig, Runner
from agentsdk.events import EventType
from agentsdk.model import ModelResponse, StopReason, Usage
from agentsdk.primitives import ToolCall
from agentsdk.tools import ApprovalPolicy
from agentsdk.workspace import DockerProvider, WorkspaceSpec

from analyst import gateway, make_dataset, pinned_image, truths, workspace

CRITERION = {"kind": "critic",
             "description": "Do the figures in the answer follow from the code and the output shown, "
                            "and does the method do what the objective asks?"}
BRIEF = f"""Write an analysis report on sales.csv, a file of 2025 orders in the analysts' shared workspace.
The report must cover:
1. data quality: exact duplicate rows, missing values, and anything else odd;
2. net revenue by region and the total net revenue;
3. the return rate of each product;
4. monthly net revenue in each region, and any month that stands out.
Plan it as nodes with assigned_role "analyst" for the computations (one per part, no dependencies), and
one node with assigned_role "writer" that depends on every analyst node and writes the report.
A node receives its dependencies' outputs by itself: never set input_refs.
Give every analyst node exactly this acceptance criterion: {json.dumps(CRITERION)}
When the plan is done, answer with the writer's report in full, exactly as the writer gave it."""

ANALYST = """You are a careful data analyst working in a shared workspace that holds sales.csv.
Columns: order_id, order_date (YYYY-MM-DD), region, product, units, unit_price, discount_pct, returned (0 or 1).
Business rules: remove exact duplicate rows before computing anything else; net revenue of a row is
units * unit_price * (1 - discount_pct / 100); revenue figures exclude returned orders; a return rate is
returned orders / all orders of the product.
Work with pandas: write a script with write_workspace_file under a name of your own (e.g. part2.py, never
a name another analyst may use) and run it with run_command, argv ["python", "part2.py"]. Never print the whole file.
As soon as you have the figures, stop calling tools. Your final answer must contain: the figures, the
complete code you ran last, and its printed output verbatim, and nothing else: no commentary, at most 600 words.
Print only what the answer needs. A reviewer will judge your answer from those alone."""

WRITER = """You write analysis reports. Write the report in Markdown from your inputs only: use every figure
exactly as the analysts gave it, invent none, and say plainly where an input is missing or doubtful.
Start with a short summary of the key findings, then one section per part."""

CRITIC = """You review data analyses. The evidence is the code and the printed output inside the answer.
Approve when the figures match the printed output and the code does what the objective asks (duplicates
removed first, returns excluded from revenue). Correct when a figure is misreported but the right value is
in the output. Escalate when the code is missing, wrong for the objective, or the output does not support it."""


class Seeder:
    """A stand-in model for the seeding run: one command, so the workspace is created, then done."""

    async def send(self, request):
        if any(m.role is Role.TOOL for m in request.messages):
            return ModelResponse(message=Message(role=Role.ASSISTANT, content="seeded"),
                                 stop_reason=StopReason.END_TURN, usage=Usage(0, 0, 0))
        call = ToolCall(id="seed", name="run_command", arguments={"argv": ["python", "-c", "print(1)"]})
        return ModelResponse(message=Message(role=Role.ASSISTANT, tool_calls=(call,)),
                             stop_reason=StopReason.TOOL_CALLS, usage=Usage(0, 0, 0))


async def seeded_snapshot(runner: Runner, rows: list[dict]) -> tuple[str, str]:
    """(snapshot id, kept workspace id) of a workspace holding sales.csv. A plan's workspace cannot be
    given files (its children share it), only a snapshot to start from (FR-169), and only the
    application takes one (P5-D22): so a one-command run with a kept, seeded workspace makes it."""
    seed = AgentSpec(id="seeder", instructions="-", preferred_model="seed:seed", tool_profile=("run_command",),
                     workspace=workspace(rows, keep=True))
    result = await runner.run(seed, "seed", RunConfig(tenant_id="demo", project_id="report", max_turns=3))
    [workspace_id] = [e.payload["workspace_id"] for e in result.events if e.event_type is EventType.WORKSPACE_CREATED]
    ref = await runner.snapshot_workspace("demo", "report", workspace_id)
    return ref.snapshot_id, workspace_id


class Logged:
    """--trace: the model client, with every answer that has text appended to a JSON-lines file."""

    def __init__(self, inner, path: Path):
        self._inner, self._path = inner, path

    async def send(self, request):
        response = await self._inner.send(request)
        if response.message.content:
            task = next((m.content for m in request.messages if m.role is Role.USER), "") or ""
            with self._path.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"task": task[:300], "answer": response.message.content}) + "\n")
        return response

    def __getattr__(self, name):
        return getattr(self._inner, name)


def graded(report: str, truth: dict) -> list[tuple[str, bool]]:
    """Each planted fact, and whether the report states it."""
    flat = report.replace(",", "")
    total = f"{truth['total_net']:.2f}"
    return [
        (f"{truth['duplicates']} duplicate rows", re.search(rf"\b{truth['duplicates']}\b", flat) is not None),
        (f"top region {truth['top_region']}", truth["top_region"] in report),
        (f"total net revenue {total}", total in flat),
        (f"most returned {truth['most_returned']}", truth["most_returned"] in report),
        ("South's August drop", re.search(r"south[^\n]{0,200}(august|aug\b|month 8)|(august|aug\b)[^\n]{0,200}south",
                                          report, re.I) is not None),
    ]


async def main(model_name: str | None, critic_name: str | None) -> None:
    rows = make_dataset()
    truth = truths(rows)
    client, registry, model = gateway(model_name)
    # The seeding Runner comes first: the analysts' spec names its snapshot, the Orchestrator holds
    # their spec, and the Runner that drives the plan must be given the Orchestrator's run_plan tool.
    seeding = Runner({"seed": Seeder()}, workspace_provider=DockerProvider())
    runner = None
    started = time.monotonic()
    try:
        snapshot, seed_space = await seeded_snapshot(seeding, rows)
        await seeding.release_workspace("demo", "report", seed_space)
        # Every analyst of the plan works in one workspace, started from the seeded snapshot.
        space = WorkspaceSpec(image=pinned_image(), scope="plan", from_snapshot=snapshot,
                              run_command_approval=ApprovalPolicy.AUTO)
        roles = {
            "analyst": AgentSpec(id="analyst", instructions=ANALYST, preferred_model=model, workspace=space,
                                 tool_profile=("run_command", "write_workspace_file"), max_output_tokens=8192),
            "writer": AgentSpec(id="writer", instructions=WRITER, preferred_model=model, max_output_tokens=4096),
        }
        critic = AgentSpec(id="critic", instructions=CRITIC, preferred_model=f"gw:{critic_name}" if critic_name else model,
                           max_output_tokens=4096)
        orchestrator = Orchestrator(roles=roles, policy=BudgetPolicy(run_ceiling_tokens=1_500_000),
                                    context_policy=ContextPolicy(context_window=128_000),
                                    gate=GatePolicy(critic=critic), role_turns={"analyst": 12, "writer": 3})
        model_client = client
        if "--trace" in sys.argv:
            log = Path(__file__).with_name("results") / f"trace-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
            log.parent.mkdir(exist_ok=True)
            model_client = Logged(client, log)
            print(f"answers: {log}")
        runner = Runner({"gw": model_client}, tools=[orchestrator.tool], workspace_provider=DockerProvider(),
                        model_registry=registry)
        config = orchestrator.config(tenant_id="demo", project_id="report", model_override=model, max_turns=8,
                                     max_output_tokens=4096)
        result = await runner.run(orchestrator.agent, BRIEF, config)
        await seeding.release_snapshot("demo", "report", snapshot)
    finally:
        if runner is not None:
            await runner.aclose()
        await seeding.aclose()
        await client.aclose()
    wall = time.monotonic() - started

    print(f"orchestrator run {result.run_id}: {result.status.value}, critic {critic.preferred_model}" + (f" ({result.error})" if result.error else ""))
    for e in result.events:
        p, node = e.payload, e.task_id
        if "--trace" in sys.argv:
            print("   .", e.event_type.value, node, json.dumps(p, default=str)[:400])
        if e.event_type is EventType.PLAN_NODE_FINISHED:
            print(f"  plan v{p['version']} node {node}: {p['status']}" + (f" ({p['reason']})" if p.get("reason") else ""))
        elif e.event_type is EventType.GATE_EVALUATED:
            print(f"  gate on {node}: signals {p['signals']} -> {p['outcome']}")
        elif e.event_type is EventType.CRITIC_VERDICT:
            print(f"  critic on {node}: {p['verdict']}")
    report = result.output or ""
    checks = graded(report, truth)
    print(f"\nreport states {sum(ok for _, ok in checks)}/{len(checks)} planted facts:")
    for label, ok in checks:
        print(f"  {'PASS' if ok else 'MISS'} {label}")
    spend = config.budget_lease.governor.spend  # the plan's: the orchestrator's own calls and every child's
    cost = f"${spend.usd:.4f}" if spend.usd is not None else "unknown"
    print(f"\n{model}: plan spent {spend.tokens} tokens, {cost} ({result.usage.total_tokens} tokens "
          f"the orchestrator's own), {wall:.0f} s")
    out = Path(__file__).with_name("results") / f"report-{time.strftime('%Y%m%d-%H%M%S')}.md"
    out.parent.mkdir(exist_ok=True)
    out.write_text(report, encoding="utf-8")
    print(f"report: {out}")


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--trace", action="store_true", help="print every event of the orchestrator run")
    parser.add_argument("--model", help="a gateway model id; DEFAULT_MODEL by default")
    parser.add_argument("--critic-model", help="the critic's gateway model id; --model's by default")
    args = parser.parse_args()
    asyncio.run(main(args.model, args.critic_model))
