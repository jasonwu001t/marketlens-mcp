"""The process that runs one ``results_query`` statement (``FileResultStore.query``).

The server starts this file with the interpreter it runs in (``python -I -B -P <this file>``) and writes one
JSON document to its stdin: the results to load, the statement the guard wrote and the limits. This process
imports no module of marketlens, only DuckDB and pyarrow, builds the connection ``store.connect`` and
``store.lock_down`` build, runs the statement and writes ONE answer to stdout: a line of JSON, then, when the
statement ran, the answer as an Arrow IPC stream.

WHY A PROCESS. ``results.query_memory_limit`` bounds DuckDB's own buffers, not what a statement's answer becomes
on its way out: ``SELECT repeat('x', 450000000)`` was copied into DuckDB, then Arrow, then Python strings and
two JSON texts in the server before any size was checked, gigabytes from one call. Here the worst a statement
can do is end this process, which the server reads as a refusal (``sql_out_of_memory``). The process maps at
most ``address_space`` bytes beyond what it maps once DuckDB has started (``RLIMIT_AS``, where the platform has
it), writes no core file, and is the kernel's first choice when memory runs out (``oom_score_adj``).

THE ANSWER IS READ IN BATCHES under a byte budget (``max_bytes``, ``results.query_answer_limit``): each batch
is counted as Arrow holds it, and the batch that takes the answer past the budget ends the statement with a
refusal (``too_large``) that names the bytes and rows read by then. So the server is handed at most the budget.
pyarrow's allocator here is the system's: mimalloc, its default on some platforms, reserves a gigabyte of
address space at its first allocation, which the cap would refuse.
"""

from __future__ import annotations

import contextlib
import json
import re
import sys
import threading
from collections.abc import Mapping
from typing import Any

#: A result id, as ``results_api.RESULT_ID_RE`` says (this process imports nothing of marketlens).
_RESULT_ID = re.compile(r"^r_[0-9a-f]{10}$")


def harden() -> None:
    """No core file, and the first process the kernel ends when memory runs out. Best effort, each on its own."""
    try:
        with open("/proc/self/oom_score_adj", "w", encoding="ascii") as handle:
            handle.write("1000")
    except OSError:
        pass
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ImportError, ValueError, OSError):
        pass


def cap_address_space(headroom: int) -> None:
    """At most ``headroom`` bytes of address space beyond what the process maps now (Linux: where
    /proc/self/status says how much that is). An allocation past it fails: DuckDB's error, or the end of the
    process, which the server reads as out of memory."""
    try:
        import resource

        with open("/proc/self/status", encoding="ascii") as status:
            for line in status:
                if line.startswith("VmSize:"):
                    size = int(line.split()[1]) * 1024 + headroom
                    resource.setrlimit(resource.RLIMIT_AS, (size, size))
                    return
    except (ImportError, ValueError, OSError):
        pass


def failure(error: BaseException) -> dict[str, Any]:
    """An error as the server reads it: a ``kind``, and DuckDB's first line where it has one (the server
    scrubs paths from it)."""
    import duckdb

    text = str(error).strip()
    first = text.splitlines()[0][:600] if text else ""
    if isinstance(error, duckdb.InterruptException):
        return {"kind": "timeout"}
    if (
        isinstance(error, (MemoryError, duckdb.OutOfMemoryException))
        or "Out of Memory Error" in first
        or "bad_alloc" in first
    ):
        return {"kind": "memory", "message": first}
    if isinstance(error, duckdb.Error):
        return {"kind": "duckdb", "message": first}
    return {"kind": "other", "type": type(error).__name__}


def run(spec: Mapping[str, Any]) -> tuple[dict[str, Any], list[Any]]:
    """Load the results, run the statement, read its answer under the budget: ``({"ok": {...}}, [schema,
    *batches])`` or ``({"error": {...}}, [])``. Its address space is capped only when ``spec`` says how far
    (``address_space``), which the server always does; the process boundary (``main``) hardens it first."""
    import duckdb

    max_rows, max_bytes = int(spec["max_rows"]), int(spec["max_bytes"])
    con = None
    try:
        con = duckdb.connect(
            ":memory:",
            config={
                "autoinstall_known_extensions": False,
                "autoload_known_extensions": False,
                "threads": int(spec["threads"]),
                "memory_limit": str(spec["memory_limit"]),
                "max_temp_directory_size": "0B",
            },
        )
        con.execute("SET TimeZone = 'UTC'")
        if spec.get("address_space"):
            cap_address_space(int(spec["address_space"]))
        for rid, path in spec["tables"]:
            if not _RESULT_ID.match(rid):
                raise ValueError("not a result id")
            con.execute(f"CREATE TABLE {rid} AS SELECT * FROM read_parquet(?)", [str(path)])
        con.execute("SET enable_external_access = false")
        con.execute("SET lock_configuration = true")
        timer = threading.Timer(float(spec["timeout"]), con.interrupt)
        timer.daemon = True
        timer.start()
        try:
            result = con.execute(str(spec["sql"]))
            reader = (
                result.to_arrow_reader(int(spec["batch_rows"]))
                if hasattr(result, "to_arrow_reader")
                else result.fetch_record_batch(int(spec["batch_rows"]))
            )
            batches, rows, size = [], 0, 0
            for batch in reader:
                rows += batch.num_rows
                size += batch.nbytes
                if size > max_bytes:
                    return {"error": {"kind": "too_large", "bytes": size, "rows": rows}}, []
                batches.append(batch)
                if rows >= max_rows:
                    break
            return {"ok": {"rows": rows, "bytes": size}}, [reader.schema, *batches]
        finally:
            timer.cancel()
    except BaseException as exc:  # noqa: BLE001 - every end is an answer
        return {"error": failure(exc)}, []
    finally:
        if con is not None:
            with contextlib.suppress(Exception):  # closing is all that is left
                con.close()


def main() -> int:
    spec = json.loads(sys.stdin.buffer.read())
    # The server's import path, so this process reads the DuckDB and pyarrow the server reads.
    sys.path[:0] = [p for p in spec.get("path", []) if isinstance(p, str) and p and p not in sys.path]
    harden()
    import pyarrow as pa

    pa.set_memory_pool(pa.system_memory_pool())  # module docstring: before anything is allocated
    answer, parts = run(spec)
    out = sys.stdout.buffer
    line = json.dumps(answer).encode("utf-8")
    # Padded so that the stream after it starts 64-byte aligned, as Arrow lays its buffers out.
    out.write(line + b" " * (-(len(line) + 1) % 64) + b"\n")
    if parts:
        schema, batches = parts[0], parts[1:]
        with pa.ipc.new_stream(out, schema) as writer:
            for batch in batches:
                writer.write_batch(batch)
    out.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
