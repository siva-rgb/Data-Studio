"""Crash recovery: the analyst's process dies mid-run, and another process finishes the same run.

On PostgreSQL a top-level run stores every tool turn as it goes. Here a victim process starts the
analyst on one question and kills itself (os._exit, no cleanup, as a crash would) just before its
Nth model call: the earlier turns, and the commands they ran, are already stored. This process then
waits for the run's lease to lapse, finds it with `Runner.recoverable`, resumes it with the same spec
and configuration, and checks that the run completes with the right answer and that no command that
finished before the crash ran again.

Orchestrated plans are not recoverable yet (`recoverable` lists them refused, `plan`): that is
agentsdk's Phase 6 increment 5. So this shows a single analyst run.

  python crash.py                    # Claude Haiku 4.5, killed before its 3rd model call
  python crash.py --model openai.gpt-4o-mini --kill-at 2

Haiku is the default because gpt-4o-mini sometimes re-checks a found answer until max_turns, after a
recovery as well as without one: that is the model, not the recovery, and it hides what this shows.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import time

from agentsdk import AgentSpec, Persistence, RunConfig, Runner
from agentsdk.config import normalise_database_url
from agentsdk.workspace import DockerProvider

from analyst import INSTRUCTIONS, OUTPUT_SCHEMA, QUESTIONS, TOOLS, correct, gateway, make_dataset, truths, workspace

TENANT, PROJECT = "demo-crash", "analyst"
KEY, QUESTION, KIND = QUESTIONS[3]  # the return-rate question
LEASE_SECONDS = 10  # how soon a dead owner's run can be taken over


class KillAt:
    """The model client, except that the process dies just before model call number `n`."""

    def __init__(self, inner, n: int):
        self._inner, self._n, self._calls = inner, n, 0

    async def send(self, request):
        self._calls += 1
        if self._calls == self._n:
            print(f"victim: killing the process before model call {self._n}", flush=True)
            os._exit(17)
        print(f"victim: model call {self._calls}", flush=True)
        return await self._inner.send(request)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def build(model_name: str | None, client_wrapper=None):
    """The same Runner wiring, agent and configuration in both processes: `resume` refuses a spec or
    configuration that differs from the one the run was started with."""
    client, registry, model = gateway(model_name)
    persistence = Persistence.postgres(normalise_database_url(os.environ["DATABASE_URL"]))
    runner = Runner({"gw": client_wrapper(client) if client_wrapper else client}, persistence=persistence,
                    workspace_provider=DockerProvider(), model_registry=registry, lease_seconds=LEASE_SECONDS)
    agent = AgentSpec(id=f"analyst-{KEY}", instructions=INSTRUCTIONS, preferred_model=model, tool_profile=TOOLS,
                      workspace=workspace(make_dataset()), max_output_tokens=4096)
    config = RunConfig(tenant_id=TENANT, project_id=PROJECT, max_turns=15, output_schema=OUTPUT_SCHEMA)
    return runner, client, agent, config


async def victim(model_name: str | None, kill_at: int) -> None:
    runner, client, agent, config = build(model_name, lambda inner: KillAt(inner, kill_at))
    handle = await runner.start(agent, QUESTION, config)
    print(f"RUN {handle.run_id}", flush=True)
    await handle.result()
    print("victim: the run ended before the kill point", flush=True)


async def recover(run_id: str, model_name: str | None) -> int:
    runner, client, agent, config = build(model_name)
    try:
        listed = None
        for _ in range(120):  # the lease lapses within LEASE_SECONDS of the last renewal
            listed = next((r for r in await runner.recoverable(TENANT, PROJECT) if r.run_id == run_id), None)
            if listed is not None:
                break
            await asyncio.sleep(1)
        if listed is None:
            print("FAIL: the run was never listed recoverable")
            return 1
        print(f"recoverable: run {run_id}, lease lapsed at {listed.lapsed_at}, previous owner {listed.owner}, "
              f"refusal {listed.refusal}")
        started = time.monotonic()
        result = await (await runner.resume(run_id, agent, config)).result()
        took = time.monotonic() - started
        # The run as Postgres holds it, both processes' parts: `result.events` has only this one's.
        record = await runner.reconstruct(run_id, TENANT, PROJECT)
        report = record.check()
    finally:
        await runner.aclose()
        await client.aclose()

    answer = result.structured.get("answer") if isinstance(result.structured, dict) else None
    expected = truths(make_dataset())[KEY]
    kinds = [e["event_type"] for e in record.events]
    cut = kinds.index("RunResumed") if "RunResumed" in kinds else len(kinds)

    def part(events):
        turns = [e["payload"]["turn"] for e in events if e["event_type"] == "ModelCalled"]
        started_calls = [e["payload"]["tool_call_id"] for e in events if e["event_type"] == "WorkspaceCommandStarted"]
        spaces = {e["payload"]["workspace_id"] for e in events if e["event_type"].startswith("WorkspaceCommand")}
        return turns, started_calls, spaces

    before, after = part(record.events[:cut]), part(record.events[cut:])
    print(f"resumed: {result.status.value} in {took:.0f} s, answer {answer!r} (want {expected!r}), "
          f"cost {result.cost_usd if result.cost_usd is not None else 'unknown (a crash makes it unknowable)'}")
    print(f"  stored record, before the crash: model calls at turns {before[0]}, commands {before[1]}")
    print(f"  stored record, after resuming:   model calls at turns {after[0]}, commands {after[1]}")
    print(f"  workspaces used: {sorted(before[2] | after[2])}")
    print(f"  record check: {len(report.discrepancies)} discrepancies, examined {report.examined}")
    checks = [
        ("the run completed with the right answer", result.status.value == "completed" and correct(expected, answer, KIND)),
        ("no command that started before the crash started again", not set(before[1]) & set(after[1])),
        ("the stored record agrees with itself (Runner.reconstruct(...).check())", not report.discrepancies),
    ]
    for label, ok in checks:
        print("PASS" if ok else "FAIL", "-", label)
    return 0 if all(ok for _, ok in checks) else 1


def main(model_name: str | None, kill_at: int) -> int:
    argv = [sys.executable, __file__, "--victim", "--kill-at", str(kill_at)] + (["--model", model_name] if model_name else [])
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=600)
    print(proc.stdout.rstrip())
    run_id = next((line.split()[1] for line in proc.stdout.splitlines() if line.startswith("RUN ")), None)
    if proc.returncode != 17 or run_id is None:
        # Only the exception's type: a database error's text can carry the connection string.
        last = (proc.stderr.strip().splitlines() or ["no error output"])[-1].split(":")[0]
        print(f"FAIL: the victim did not die at its kill point (exit {proc.returncode}): {last}")
        return 1
    print(f"victim: exit {proc.returncode}, run {run_id} left running with nobody driving it")
    return asyncio.run(recover(run_id, model_name))


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", default="bedrock.anthropic.claude-haiku-4-5", help="a gateway model id")
    parser.add_argument("--kill-at", type=int, default=3, help="die just before this model call (2 or more)")
    parser.add_argument("--victim", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.victim:
        asyncio.run(victim(args.model, args.kill_at))
    else:
        sys.exit(main(args.model, args.kill_at))
