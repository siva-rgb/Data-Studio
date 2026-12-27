"""Tests in the real Docker sandbox; skipped when Docker or the image is missing."""

import asyncio

import pytest

import fake_vercel

from studio.sandbox import Sandboxes, SandboxError, image
from vercel.sandbox import NetworkPolicy

from studio.vercel_sandbox import VercelSandboxes

try:
    image()
except SandboxError as exc:
    pytest.skip(str(exc), allow_module_level=True)

CSV = ("order_id;code;date;region;amount\n" + "".join(
    f"{i};{i % 7:03d};2025-{i % 12 + 1:02d}-03;{'North' if i % 3 else 'Süd'};{i * 1.5}\n" for i in range(300))
    + "299;005;2025-12-03;North;448.5\n")
CODE = """
fig = px.bar(df.groupby('region', as_index=False)['amount'].sum(), x='region', y='amount', title='By region')
show_chart(fig)
show_table(df.groupby('region')['amount'].describe(), 'Stats')
len(df)
"""


@pytest.fixture(params=["docker", "vercel"])
def make(request, tmp_path, monkeypatch):
    if request.param == "docker":
        return lambda: Sandboxes(lambda name: tmp_path / name)
    fake_vercel.install(monkeypatch)
    return lambda: VercelSandboxes(lambda name: (tmp_path / name).read_bytes())


def test_ingest_run_errors_and_isolation(tmp_path, make):
    async def go():
        (tmp_path / "one").write_bytes(CSV.encode("cp1252"))
        (tmp_path / "bad").write_bytes(b"not a workbook")
        boxes = make()
        try:
            with pytest.raises(SandboxError, match="could not be read as XLSX"):
                await boxes.ingest("bad", "xlsx")
            profile = await boxes.ingest("one", "csv")
            return profile, await boxes.run("one", "csv", CODE), await boxes.run("one", "csv", "x = 1\ndf['nope']"), \
                await boxes.run("one", "csv", "import urllib.request as u\nu.urlopen('http://1.1.1.1', timeout=3)")
        finally:
            await boxes.close()

    profile, good, bad, network = asyncio.run(go())
    kinds = {c["name"]: c["kind"] for c in profile["columns"]}
    assert kinds == {"order_id": "number", "code": "text", "date": "date", "region": "text", "amount": "number"}
    assert profile["rows"] == 301 and profile["duplicates"] == 1 and profile["preview"][1][1] == "001"
    assert any(top[0] == "Süd" for c in profile["columns"] if c["name"] == "region" for top in c["top"])
    assert profile["charts"] and profile["questions"]
    assert good.ok and good.text == "301"
    chart, table = good.blocks
    assert chart["title"] == "By region" and sum(chart["figure"]["data"][0]["y"]) == sum(i * 1.5 for i in range(300)) + 448.5
    assert table["columns"][0] == "region" and len(table["rows"]) == 2
    assert not bad.ok and "KeyError (line 2)" in bad.text
    assert not network.ok


def test_steps_share_variables_and_invented_data_is_refused(tmp_path, make):
    (tmp_path / "one").write_bytes(b"day,n\n2025-01-01,1\n2025-02-01,2\n")
    steps = [
        ("m = pd.read_csv('sales.csv').groupby(df['day'].dt.to_period('M'))['n'].sum().reset_index()", True),
        ("show_chart(px.line(m, x='day', y='n'), 'Periods')", True),
        ("df = pd.DataFrame({'n': np.random.randint(1, 9, 5)})\ndf.sum()", False),
        ("import pandas as pd\nf = pd.DataFrame({'a': [1, 2]})\nshow_chart(px.bar(f, x='a'))", False),
        ("forgotten = px.bar(df, x='day', y='n', title='Forgotten')", True),
        ("df = df[df['n'] > 1]\nlen(df)", True),
        ("len(df)", True),
    ]

    async def go():
        boxes = make()
        try:
            await boxes.ingest("one", "csv")
            done = [await boxes.run("one", "csv", code, i == 0) for i, (code, _) in enumerate(steps)]
            return done, await boxes.run("one", "csv", "print(len(df), 'm' in globals())", True)
        finally:
            await boxes.close()

    done, fresh = asyncio.run(go())
    assert [d.ok for d in done] == [ok for _, ok in steps], [d.text for d in done]
    assert done[1].blocks[0]["figure"]["data"][0]["x"] == ["2025-01", "2025-02"]
    assert "real table" in done[2].text and "not computed" in done[3].text and done[6].text == "1"
    assert [b["title"] for b in done[4].blocks] == ["Forgotten"] and not done[5].blocks and not done[6].blocks
    assert fresh.text == "2 False"


def test_vercel_machines_are_offline_and_deleted(tmp_path, monkeypatch):
    fake = fake_vercel.install(monkeypatch)
    (tmp_path / "one").write_bytes(b"a\n1\n2\n")

    async def go():
        boxes = VercelSandboxes(lambda name: (tmp_path / name).read_bytes())
        await boxes.ingest("one", "csv")
        assert fake.running() == []
        assert (await boxes.run("one", "csv", "x = 5", True)).ok
        assert (await boxes.run("one", "csv", "x + len(df)", False)).text == "7"
        slow = asyncio.create_task(boxes.run("one", "csv", "import time\ntime.sleep(60)", False))
        await asyncio.sleep(2)
        slow.cancel()
        with pytest.raises(asyncio.CancelledError):
            await slow
        await boxes.finish("one")
        # Another server finds the base ready, and an unready one is not built twice.
        await VercelSandboxes(lambda name: (tmp_path / name).read_bytes()).ingest("one", "csv")
        fake.base.current_snapshot_id = None
        with pytest.raises(SandboxError, match="being prepared"):
            await VercelSandboxes(None).ingest("one", "csv")

    asyncio.run(go())
    assert fake.running() == [] and fake.killed == 1 and fake.bases == 1
    assert len(fake.forks) == 3 and all(f["network_policy"] == NetworkPolicy.deny_all() and f["persistent"] is False for f in fake.forks)
