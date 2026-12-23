"""results_query runs in a process of its own and bounds its answer in bytes (results/query_child.py).

A table-less ``SELECT repeat('x', N)`` passed the guard and was copied whole into DuckDB, Arrow, Python strings
and two JSON texts in the server before any size was checked. An answer past ``results.query_answer_limit`` is
now refused by name before the server holds it, a statement that runs out of memory ends its own process and
not the server, and the server's peak memory does not grow by the answer."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
import time

import pytest
from coresupport import run

from marketlens_mcp import config as cfg
from marketlens_mcp.plugin_api import ToolError
from marketlens_mcp.results import query_child
from marketlens_mcp.results import store as store_module
from marketlens_mcp.results import tools as rt
from marketlens_mcp.results.store import StoreLimits, StoreRoot
from marketlens_mcp.results_api import QueryRefused, ResultMarker
from marketlens_mcp.testing import call_tool, make_context

SPECS = {s.name: s for s in rt.SPECS}
#: 50 MB in one cell: past the default answer limit (32MB), far below DuckDB's default memory limit (1GB).
BIG = "SELECT repeat('x', 50000000) AS a"
#: 900 MB in one cell, asked for at once: past the address space a query process has under a 64MB memory limit
#: (``store._run_apart``), so it is refused before any of it is touched, and a test of it holds no 900 MB.
HUGE = "SELECT repeat('x', 900000000) AS a"


def session(tmp_path, **limits):
    return StoreRoot(tmp_path / "cache", StoreLimits(**limits)).session("s")


def test_an_answer_past_the_answer_limit_is_refused_by_name(tmp_path):
    with pytest.raises(QueryRefused) as info:
        session(tmp_path).query(BIG, max_rows=5)
    assert info.value.code == "sql_answer_too_large"
    assert info.value.message.startswith(
        "The answer is larger than results.query_answer_limit (32MB): 1 row(s)"
    )
    assert "left(col, 200)" in info.value.message


def test_results_query_answers_it_as_a_tool_error_and_the_next_query_runs(tmp_path):
    store = session(tmp_path)
    ctx = make_context(store=store)
    with pytest.raises(ToolError) as info:
        run(call_tool(SPECS["results_query"], ctx, sql=BIG))
    assert info.value.code == "sql_answer_too_large"
    out = run(call_tool(SPECS["results_query"], ctx, sql="SELECT 42 AS n"))
    assert out.rows == [{"n": 42}]


def test_a_statement_that_runs_duckdb_out_of_memory_is_refused_and_the_server_carries_on(tmp_path):
    store = session(tmp_path, query_memory_limit="64MB")
    with pytest.raises(QueryRefused) as info:
        store.query(HUGE, max_rows=5)
    assert info.value.code == "sql_out_of_memory"
    # DuckDB's own words follow in brackets when it said any; which words depends on where the allocation failed.
    assert info.value.message.startswith("The query ran out of memory and was stopped"), info.value.message
    assert "results.query_memory_limit (64MB)" in info.value.message
    assert store.query("SELECT 42 AS n", max_rows=5).table.to_pylist() == [{"n": 42}]


_PEAK = textwrap.dedent(
    """
    import json, pathlib, sys
    from marketlens_mcp.results.store import StoreLimits, StoreRoot
    from marketlens_mcp.results_api import QueryRefused

    def peak():
        with open("/proc/self/status", encoding="ascii") as status:
            for line in status:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) * 1024

    store = StoreRoot(pathlib.Path(sys.argv[1]), StoreLimits(query_memory_limit=sys.argv[3])).session("s")
    store.query("SELECT 1 AS warm", max_rows=5)
    before = peak()
    try:
        store.query(sys.argv[2], max_rows=5)
        code = None
    except QueryRefused as exc:
        code = exc.code
    print(json.dumps({"code": code, "grew": peak() - before}))
    """
)


@pytest.mark.skipif(
    not os.path.exists("/proc/self/status"), reason="the peak (VmHWM) is read from Linux's /proc"
)
@pytest.mark.parametrize(
    ("sql", "limit", "code"),
    [(BIG, StoreLimits.query_memory_limit, "sql_answer_too_large"), (HUGE, "64MB", "sql_out_of_memory")],
)
def test_the_servers_peak_memory_does_not_grow_by_the_answer(tmp_path, sql, limit, code):
    """In a fresh interpreter, so that its peak is this query's: the 50 MB cell (or the 900 MB one) never
    reaches the server's process. Before, the 50 MB one alone grew it by more than 100 MB."""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    done = subprocess.run(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, "-c", _PEAK, str(tmp_path / "cache"), sql, limit],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=300,
        check=True,
    )
    got = json.loads(done.stdout.strip().splitlines()[-1])
    assert got["code"] == code
    assert got["grew"] < 8 * 2**20, got


def _fake_child(tmp_path, monkeypatch, body: str) -> None:
    path = tmp_path / "fake_child.py"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    monkeypatch.setattr(store_module, "QUERY_CHILD", path)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_a_query_process_that_dies_is_out_of_memory(tmp_path, monkeypatch):
    store = session(tmp_path)
    _fake_child(tmp_path, monkeypatch, "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n")
    with pytest.raises(QueryRefused) as info:
        store.query("SELECT 1 AS n", max_rows=5)
    assert info.value.code == "sql_out_of_memory"
    assert info.value.message.startswith("The query ran out of memory and was stopped: it may use")


def test_a_query_process_that_hangs_is_stopped_at_the_deadline(tmp_path, monkeypatch):
    store = session(tmp_path, query_timeout_seconds=1)
    monkeypatch.setattr(store_module, "QUERY_CHILD_GRACE_SECONDS", 0.5)
    _fake_child(tmp_path, monkeypatch, "import time\ntime.sleep(60)\n")
    started = time.monotonic()
    with pytest.raises(QueryRefused) as info:
        store.query("SELECT 1 AS n", max_rows=5)
    assert info.value.code == "sql_timeout"
    assert time.monotonic() - started < 10


def test_a_query_process_that_writes_more_than_an_answer_may_hold_is_stopped(tmp_path, monkeypatch):
    store = session(tmp_path, query_answer_limit="1MB")
    _fake_child(tmp_path, monkeypatch, "import sys\nsys.stdout.buffer.write(b'x' * (64 << 20))\n")
    with pytest.raises(RuntimeError, match="more than an answer may hold"):
        store.query("SELECT 1 AS n", max_rows=5)


def test_a_query_process_that_fails_without_an_answer_is_the_servers_fault(tmp_path, monkeypatch):
    store = session(tmp_path)
    _fake_child(tmp_path, monkeypatch, "raise SystemExit(3)\n")
    with pytest.raises(RuntimeError, match=re.escape("the query process failed (exit 3)")):
        store.query("SELECT 1 AS n", max_rows=5)


def test_the_query_process_is_given_no_key_or_setting_of_the_servers(tmp_path, monkeypatch):
    store = session(tmp_path)
    seen = tmp_path / "env.json"
    monkeypatch.setenv("ALPACA_API_SECRET_KEY", "not-for-the-child")
    _fake_child(
        tmp_path,
        monkeypatch,
        f"import json, os\njson.dump(dict(os.environ), open({str(seen)!r}, 'w', encoding='utf-8'))\n",
    )
    with pytest.raises(RuntimeError):
        store.query("SELECT 1 AS n", max_rows=5)
    env = json.loads(seen.read_text(encoding="utf-8"))
    assert "ALPACA_API_SECRET_KEY" not in env
    assert env["MALLOC_ARENA_MAX"] == "2"
    allowed = {
        "PATH",
        "SYSTEMROOT",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "__CF_USER_TEXT_ENCODING",
        "MALLOC_ARENA_MAX",
    }
    assert set(env) <= allowed


def _spec(sql: str, **over):
    spec = {
        "tables": [],
        "sql": sql,
        "threads": 1,
        "memory_limit": "64MB",
        "timeout": 10,
        "max_rows": 1000,
        "max_bytes": 1 << 20,
        "batch_rows": 64,
        "address_space": None,  # never cap the test's own process
    }
    spec.update(over)
    return spec


def test_the_query_process_reads_its_answer_in_batches_and_stops_at_the_budget():
    answer, parts = query_child.run(_spec("SELECT range AS n FROM range(100000)", max_bytes=4000))
    assert answer["error"]["kind"] == "too_large"
    assert 4000 < answer["error"]["bytes"] <= 4000 + 64 * 8 + 64
    assert answer["error"]["rows"] % 64 == 0 and parts == []
    answer, parts = query_child.run(_spec("SELECT range AS n FROM range(100)"))
    assert answer == {"ok": {"rows": 100, "bytes": sum(b.nbytes for b in parts[1:])}}
    assert [r["n"] for b in parts[1:] for r in b.to_pylist()] == list(range(100))


def test_the_query_process_reads_no_file_and_changes_no_setting():
    """The guard refuses these before they get here (the belt); the process's connection is the wall."""
    answer, _ = query_child.run(_spec("SELECT * FROM read_csv('/etc/hosts')"))
    assert answer["error"]["kind"] == "duckdb" and "disabled" in answer["error"]["message"]
    answer, _ = query_child.run(_spec("SET enable_external_access = true"))
    assert answer["error"]["kind"] == "duckdb"
    answer, _ = query_child.run(_spec("SELECT 1", tables=[["x; DROP TABLE y", "/nowhere.parquet"]]))
    assert answer["error"] == {"kind": "other", "type": "ValueError"}


def test_the_answer_limit_is_a_setting_of_at_least_1mb(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("MARKETLENS_CONFIG", raising=False)
    assert cfg.load_config().results["query_answer_limit"] == "32MB"
    assert StoreLimits.from_config(cfg.load_config().results).query_answer_bytes == 32_000_000
    path = tmp_path / "xdg" / "marketlens" / "config.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("results:\n  query_answer_limit: 999KB\n", encoding="utf-8")
    with pytest.raises(
        cfg.ConfigError, match=r"results.query_answer_limit must be at least 1MB \(got '999KB'\)"
    ):
        cfg.load_config()
    path.write_text("results:\n  query_answer_limit: 16MiB\n", encoding="utf-8")
    assert StoreLimits.from_config(cfg.load_config().results).query_answer_bytes == 16 * 2**20


def test_an_answer_too_large_to_show_is_stored_without_being_made_into_rows(tmp_path, monkeypatch):
    """Sized from Arrow first: 200,000 characters cannot be 24,000 bytes of JSON, so no Python row or JSON
    text is made of them to find that out."""
    ctx = make_context(store=session(tmp_path))

    def made(table):
        raise AssertionError(f"rows were made of an answer of {table.nbytes:,} bytes")

    monkeypatch.setattr(rt, "table_rows", made)
    out = run(call_tool(SPECS["results_query"], ctx, sql="SELECT repeat('x', 200000) AS a"))
    assert isinstance(out, ResultMarker) and out.row_count == 1
    said = r"The answer \(1 rows, at least 50,00\d bytes as JSON\) is larger than results\.query_max_bytes \(24,000"
    assert any(re.match(said, n) for n in out.notes), out.notes
