"""The result store (contract 5.1 and 5.4 steps 6 and 8-11).

Layout::

    <cache_dir>/results/
      .lock                      portable lock file
      <session_key>/
        r_<10 hex>.parquet       zstd; written to a temp name, then renamed
        r_<10 hex>.json          sidecar: {"info": ResultInfo, "preview": Preview}

A ``StoreRoot`` owns the cache directory (eviction, usage, purge); a
``FileResultStore`` is one MCP session's view (it implements the
``results_api.ResultStore`` protocol). No filesystem path ever leaves this
module in a return value or an error text.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import pathlib
import secrets
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from marketlens_schema import BUILTIN_MODELS, SCHEMA_VERSION, CanonicalModel, PaginationState, Provenance

from .. import paths
from ..config import size_bytes
from ..results_api import (
    RESULT_ID_RE,
    AbsenceReason,
    ColumnInfo,
    OutputRisk,
    Preview,
    QueryRefused,
    ResultInfo,
    ResultMarker,
    ResultNotFound,
    RowsOf,
    StoreUsage,
)
from . import evict as _evict
from . import guard
from .arrow import (
    column_infos,
    column_infos_for,
    column_infos_from_schema,
    json_safe,
    sql_ident,
    unique_names,
)
from .evict import StoreLockTimeout
from .marker import GROUPS_SAMPLE, PREVIEW_ROWS, build_marker, truncate_strings, with_null_reasons

__all__ = ["FileResultStore", "QueryOutcome", "StoreLimits", "StoreLockTimeout", "StoreRoot"]

_NESTED_PREFIXES = ("STRUCT", "MAP")

log = logging.getLogger("marketlens")

#: DuckDB's worker threads per connection, the server's and a query process's alike.
QUERY_THREADS = 2
#: The process a ``results_query`` statement runs in (``query_child``; ``FileResultStore.query``).
QUERY_CHILD = pathlib.Path(__file__).with_name("query_child.py")
#: How long past ``results.query_timeout_seconds`` the server waits for that process to start, load the results
#: the statement reads and hand its answer over, before it is stopped and the query answers ``sql_timeout``.
QUERY_CHILD_GRACE_SECONDS = 30.0
#: Rows per Arrow batch the query process reads; its byte budget is checked after each.
QUERY_CHILD_BATCH_ROWS = 1024
#: Address space the query process may map, past what it maps once DuckDB has connected, beyond
#: ``results.query_memory_limit`` and twice the answer budget (``results.query_answer_limit``): thread stacks, malloc
#: arenas, the libraries' own allocations. Measured on Linux (aarch64, DuckDB 1.5.6, pyarrow's system pool, two malloc
#: arenas) with a 64MB memory limit and a 32MB answer limit: a grouping, a self join, a window, a sort and 50,000 rows
#: over a 200,000-row result each answer with 32 MiB of it. So the process's memory is what those two settings say,
#: near enough for a host that caps the server's memory to plan them from it (README). An allocation past the cap
#: fails before any of it is touched: the statement is refused as out of memory.
QUERY_CHILD_SLACK_BYTES = 64 * 2**20
#: The environment the query process is given: no key, no token, nothing of the server's settings.
_CHILD_ENV = ("PATH", "SYSTEMROOT", "LANG", "LC_ALL")
#: And glibc's malloc held to two arenas: each one more reserves 64 MiB of the capped address space.
_CHILD_MALLOC = {"MALLOC_ARENA_MAX": "2"}
#: How a query process that ran out of memory ends on POSIX: killed by the kernel, or aborted by a failed
#: allocation.
_DIED_OF_MEMORY = frozenset(
    -getattr(signal, name) for name in ("SIGKILL", "SIGABRT", "SIGSEGV", "SIGBUS") if hasattr(signal, name)
)


@dataclass(frozen=True)
class StoreLimits:
    """Result settings (config ``results.*`` plus ``fetch.max_rows``)."""

    inline_max_rows: int = 200
    inline_max_tokens: int = 6000
    query_max_rows: int = 200
    query_max_bytes: int = 24_000
    query_timeout_seconds: float = 10
    query_memory_limit: str = "1GB"
    query_answer_limit: str = "32MB"
    ttl_hours: float = 24
    max_bytes: int = 5 * 2**30
    fetch_max_rows: int = 50_000
    export_dir: str | None = None

    @classmethod
    def from_config(cls, results: Mapping[str, Any], fetch_max_rows: int = 50_000) -> StoreLimits:
        return cls(
            inline_max_rows=results["inline_max_rows"],
            inline_max_tokens=results["inline_max_tokens"],
            query_max_rows=results["query_max_rows"],
            query_max_bytes=results["query_max_bytes"],
            query_timeout_seconds=results["query_timeout_seconds"],
            query_memory_limit=results["query_memory_limit"],
            query_answer_limit=results.get("query_answer_limit", cls.query_answer_limit),
            ttl_hours=results["ttl_hours"],
            max_bytes=int(results["max_store_gb"] * 2**30),
            fetch_max_rows=fetch_max_rows,
            export_dir=results.get("export_dir"),
        )

    @property
    def query_answer_bytes(self) -> int:
        """``query_answer_limit`` in bytes: the most a ``results_query`` answer may hold, as Arrow holds it."""
        return size_bytes(self.query_answer_limit)


@dataclass(frozen=True)
class QueryOutcome:
    """What a guarded results_query produced (before inline-or-store)."""

    table: pa.Table
    row_count: int
    truncated: bool
    executed_sql: str
    result_ids: tuple[str, ...]
    risk: OutputRisk
    renamed: tuple[tuple[str, str], ...] = ()
    notes: tuple[str, ...] = ()


def _whole_numbers(table: pa.Table) -> pa.Table:
    """Whole-number decimal columns as BIGINT when every value fits: DuckDB's
    HUGEINT, the type of sum() over integers, reaches Arrow as decimal(38, 0)
    and would be answered as a string next to a count's number."""
    for i, field in enumerate(table.schema):
        if pa.types.is_decimal(field.type) and field.type.scale == 0:
            try:
                column = table.column(i).cast(pa.int64())
            except (pa.ArrowInvalid, OverflowError):
                continue
            table = table.set_column(i, field.with_type(pa.int64()), column)
    return table


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _private_file(path: pathlib.Path) -> None:
    if os.name == "posix":
        os.chmod(path, 0o600)


def _private_dir(path: pathlib.Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(path, 0o700)


def connect(limits: StoreLimits) -> duckdb.DuckDBPyConnection:
    """A fresh in-memory connection with extension auto-install/-load off."""
    con = duckdb.connect(
        ":memory:",
        config={
            "autoinstall_known_extensions": False,
            "autoload_known_extensions": False,
            "threads": QUERY_THREADS,
            "memory_limit": limits.query_memory_limit,
            "max_temp_directory_size": "0B",
        },
    )
    con.execute("SET TimeZone = 'UTC'")
    return con


def lock_down(con: duckdb.DuckDBPyConnection) -> None:
    """After this, the connection cannot read or write any file, install or
    load an extension, or change its configuration back."""
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")


def _holds(t: pa.DataType, kind: Callable[[pa.DataType], bool]) -> bool:
    """A type of ``kind``, or a list, struct, map or union with one anywhere inside."""
    return kind(t) or any(_holds(t.field(i).type, kind) for i in range(t.num_fields))


def _plain_types(table: pa.Table, limits: StoreLimits) -> tuple[pa.Table, list[str]]:
    """Columns that Parquet cannot store or Python cannot read, in a form both
    can, with a note for each kind: an INTERVAL (Arrow month_day_nano) or a
    UNION (Arrow union), or a list, struct or map holding one, as DuckDB's text
    of it, a TIMESTAMP_NS cut to microseconds."""
    intervals = [i for i, f in enumerate(table.schema) if _holds(f.type, pa.types.is_interval)]
    unions = [
        i for i, f in enumerate(table.schema) if i not in intervals and _holds(f.type, pa.types.is_union)
    ]
    texts = sorted(intervals + unions)
    nanos = [i for i, f in enumerate(table.schema) if pa.types.is_timestamp(f.type) and f.type.unit == "ns"]
    notes = []
    if texts:
        names = [table.schema.field(i).name for i in texts]
        con = connect(limits)
        try:
            lock_down(con)
            con.register("t", table.select(texts))
            types = [r[1] for r in con.execute("DESCRIBE t").fetchall()]
            cast = ", ".join(f"CAST({sql_ident(n)} AS VARCHAR)" for n in names)
            text = con.execute(f"SELECT {cast} FROM t").to_arrow_table()
        finally:
            con.close()
        for j, i in enumerate(texts):
            table = table.set_column(i, pa.field(names[j], pa.string()), text.column(j))
        if intervals:
            j = texts.index(intervals[0])
            shown = ", ".join(table.schema.field(i).name for i in intervals)
            notes.append(
                f"Interval column(s) {shown} are text in DuckDB's form ('1 day 02:00:00'); CAST({sql_ident(names[j])} AS "
                f"{types[j]}) reads one back, and epoch() of an interval gives seconds."
            )
        if unions:
            j = texts.index(unions[0])
            shown = ", ".join(table.schema.field(i).name for i in unions)
            notes.append(
                f"Union column(s) {shown} are text in DuckDB's form, each value without the member it was in "
                f"({names[j]} was {types[j]}); CAST({sql_ident(names[j])} AS <a member's type>) reads one back."
            )
    for i in nanos:
        field = table.schema.field(i)
        us = pa.timestamp("us", tz=field.type.tz)
        table = table.set_column(i, field.with_type(us), table.column(i).cast(us, safe=False))
    if nanos:
        shown = ", ".join(table.schema.field(i).name for i in nanos)
        notes.append(f"Nanosecond timestamp column(s) {shown} are cut to microseconds.")
    return table, notes


class StoreRoot:
    """The cache directory's result store: sessions, eviction, usage."""

    def __init__(
        self,
        cache_dir: pathlib.Path,
        limits: StoreLimits | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        lock_timeout: float = 5.0,
        models: Mapping[str, type[CanonicalModel]] | None = None,
    ):
        self.cache_dir = pathlib.Path(cache_dir)
        self.results_dir = self.cache_dir / "results"
        self.limits = limits or StoreLimits()
        self.clock = clock or _utcnow
        self.lock_timeout = lock_timeout
        self.models: dict[str, type[CanonicalModel]] = dict(BUILTIN_MODELS)
        if models:
            self.models.update(models)
        self._sessions: dict[str, FileResultStore] = {}
        self._mutex = threading.Lock()

    def now(self) -> datetime:
        return self.clock()

    def session(self, session_key: str) -> FileResultStore:
        with self._mutex:
            if session_key not in self._sessions:
                self._sessions[session_key] = FileResultStore(self, session_key)
            return self._sessions[session_key]

    def ensure_dirs(self) -> None:
        """The results folder, owner-only, and the cache folder, owner-only when
        it is created here (an existing one, MARKETLENS_CACHE_DIR, keeps its mode)."""
        paths.ensure_private_dir(self.cache_dir)
        _private_dir(self.results_dir)

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        self.ensure_dirs()
        with _evict.store_lock(self.results_dir, timeout=self.lock_timeout):
            yield

    def evict(self, *, protect: Sequence[str] = ()) -> _evict.EvictReport:
        with self.lock():
            return _evict.evict(
                self.results_dir, now=self.now(), max_bytes=self.limits.max_bytes, protect=protect
            )

    def usage(self) -> StoreUsage:
        entries = [e for e in _evict.scan(self.results_dir) if e.expires_at > self.now()]
        return StoreUsage(
            results=len(entries),
            bytes=sum(e.bytes for e in entries),
            max_bytes=self.limits.max_bytes,
            oldest_created_at=min((e.created_at for e in entries), default=None),
        )

    def purge(self) -> int:
        """Delete every stored result in the cache directory (all sessions)."""
        with self.lock():
            entries = _evict.scan(self.results_dir)
            for e in entries:
                for f in e.files:
                    with contextlib.suppress(FileNotFoundError):
                        f.unlink()
            _evict.evict(self.results_dir, now=self.now(), max_bytes=self.limits.max_bytes)
            return len(entries)


class _Session:
    """ResultSession: a locked-down in-memory DuckDB over some results."""

    def __init__(self, store: FileResultStore, infos: dict[str, ResultInfo]):
        self._store = store
        self._infos = infos
        self._con = connect(store.limits)
        try:
            for rid in infos:
                self._con.execute(
                    f"CREATE TABLE {rid} AS SELECT * FROM read_parquet(?)", [str(store._parquet(rid))]
                )
            lock_down(self._con)
        except Exception:
            self._con.close()
            raise

    def table(self, result_id: str) -> str:
        if result_id not in self._infos:
            raise KeyError(result_id)
        return result_id

    def info(self, result_id: str) -> ResultInfo:
        if result_id not in self._infos:
            raise KeyError(result_id)
        return self._infos[result_id]

    def query(self, sql: str, params: Sequence[Any] = ()) -> pa.Table:
        return self._store._run(self._con, sql, params)

    def close(self) -> None:
        self._con.close()


class FileResultStore:
    """One MCP session's view of the store (``results_api.ResultStore``)."""

    def __init__(self, root: StoreRoot, session_key: str):
        self._root = root
        self._key = session_key
        self._created: dict[str, datetime] = {}
        self._dropped: set[str] = set()

    # -- protocol ---------------------------------------------------------------------------

    @property
    def session_key(self) -> str:
        return self._key

    @property
    def limits(self) -> StoreLimits:
        return self._root.limits

    @property
    def root(self) -> pathlib.Path:
        """The cache directory (for scrubbing; never shown to the model)."""
        return self._root.cache_dir

    @property
    def models(self) -> Mapping[str, type[CanonicalModel]]:
        return self._root.models

    def now(self) -> datetime:
        return self._root.now()

    def info(self, result_id: str) -> ResultInfo:
        info, _ = self._load(result_id)
        return info

    def list(self) -> list[ResultInfo]:
        out = []
        if self._dir.is_dir():
            for sidecar in self._dir.glob("r_*.json"):
                try:
                    out.append(self.info(sidecar.stem))
                except ResultNotFound:
                    continue
        return sorted(out, key=lambda i: (i.created_at, i.result_id), reverse=True)

    def live_ids(self) -> set[str]:
        return {i.result_id for i in self.list()}

    def put(
        self,
        table: pa.Table,
        *,
        tool: str,
        model: str,
        provenance: Provenance,
        absent: dict[str, AbsenceReason] | None = None,
        pagination: PaginationState | None = None,
        risk: OutputRisk = "api_structured",
        parents: Sequence[str] = (),
        time_column: str | None = None,
        group_column: str | None = None,
        column_units: dict[str, str] | None = None,
        column_sources: dict[str, str] | None = None,
        column_roles: dict[str, str] | None = None,
        rows_of: RowsOf | None = None,
    ) -> ResultInfo:
        """``column_sources`` and ``column_roles``: the source_model and role of
        carried columns (a query answer's), as ``column_units`` gives their units.
        A result computed from others (``parents``) has a column's role only from
        ``column_roles``, never from its model's x-role or a field's metadata: an
        analytics output can aggregate or relabel rows (a week's mean dated at
        the week's start, beside its last row's knowledge time). ``rows_of``: the
        fetched market data a query answer or analytics output holds or was
        computed from, and when each of its rows became known (``RowsOf``)."""
        absent = dict(absent or {})
        cls = self.models.get(model)
        table, columns = self._columns(
            table, cls, column_units or {}, column_sources or {}, column_roles or {}
        )
        if parents:
            shown = column_roles or {}
            columns = [
                c.model_copy(update={"role": None}) if c.role and shown.get(c.name) != c.role else c
                for c in columns
            ]
        if cls is not None:
            time_column = time_column or cls.time_column
            group_column = group_column or cls.group_column
        names = set(table.column_names)
        time_column = time_column if time_column in names else None
        group_column = group_column if group_column in names else None
        columns, preview = self._summarise(table, columns, time_column, group_column)
        columns = with_null_reasons(columns, absent)
        self._root.ensure_dirs()
        _private_dir(self._dir)
        rid = self._new_id()
        parquet = self._parquet(rid)
        tmp = parquet.with_name(parquet.name + ".tmp")
        pq.write_table(table, tmp, compression="zstd")
        _private_file(tmp)
        os.replace(tmp, parquet)
        now = self.now()
        info = ResultInfo(
            result_id=rid,
            tool=tool,
            model=model,
            schema_version=SCHEMA_VERSION,
            row_count=table.num_rows,
            bytes=parquet.stat().st_size,
            columns=columns,
            created_at=now,
            expires_at=now + timedelta(hours=self.limits.ttl_hours),
            provenance=provenance,
            absent=absent,
            pagination=pagination,
            risk=risk,
            parents=list(parents),
            time_column=time_column,
            group_column=group_column,
            rows_of=rows_of,
        )
        sidecar = self._sidecar(rid)
        tmp = sidecar.with_name(sidecar.name + ".tmp")
        tmp.write_text(
            json.dumps({"info": info.model_dump(mode="json"), "preview": preview.model_dump(mode="json")}),
            encoding="utf-8",
        )
        _private_file(tmp)
        os.replace(tmp, sidecar)
        self._created[rid] = info.expires_at
        try:
            self._root.evict(protect=[rid])
        except StoreLockTimeout:
            log.warning("result store eviction skipped after a put: the store is locked by another process")
        return info

    def open(self, result_ids: Sequence[str]) -> contextlib.AbstractContextManager[_Session]:
        infos = {rid: self.info(rid) for rid in dict.fromkeys(result_ids)}

        @contextlib.contextmanager
        def _ctx() -> Iterator[_Session]:
            session = _Session(self, infos)
            try:
                yield session
            finally:
                session.close()

        return _ctx()

    def read(self, result_id: str, *, columns: Sequence[str] | None = None, limit: int) -> pa.Table:
        self.info(result_id)
        table = pq.read_table(
            self._parquet(result_id), columns=list(columns) if columns is not None else None
        )
        return table.slice(0, max(0, limit))

    def drop(self, result_id: str) -> bool:
        try:
            self.info(result_id)
        except ResultNotFound:
            return False
        for f in (self._parquet(result_id), self._sidecar(result_id)):
            with contextlib.suppress(FileNotFoundError):
                f.unlink()
        self._dropped.add(result_id)
        return True

    def usage(self) -> StoreUsage:
        return self._root.usage()

    # -- beyond the protocol (results tools) ------------------------------------------------

    def marker(self, result_id: str, *, notes: Sequence[str] = ()) -> ResultMarker:
        info, preview = self._load(result_id)
        return build_marker(info, preview, notes=notes, models=self.models)

    def query(self, sql: str, *, max_rows: int, store: bool = False) -> QueryOutcome:
        """Guard, force the limit, run in a locked-down connection in a process of its own (5.4;
        ``query_child``), whose answer is at most ``results.query_answer_limit`` as Arrow holds it."""
        checked = guard.check(sql, live_ids=self.live_ids(), gone=self._gone)
        cap = self.limits.fetch_max_rows if store else max_rows
        executed = guard.render(guard.force_limit(checked.ast, cap))
        infos = {rid: self.info(rid) for rid in dict.fromkeys(checked.result_ids)}
        try:
            table = self._run_apart(executed, list(infos), rows=cap + 1)
        except QueryRefused as exc:
            if exc.code == "sql_error":
                exc.hint = guard.error_hint(exc.message, checked.ast)
            raise
        risks = {info.risk for info in infos.values()}
        truncated = table.num_rows > cap
        table, renamed = unique_names(table.slice(0, cap))
        table, notes = _plain_types(table, self.limits)
        table = _whole_numbers(table)
        return QueryOutcome(
            table=table,
            row_count=table.num_rows,
            truncated=truncated,
            executed_sql=executed,
            result_ids=checked.result_ids,
            risk="external_text" if "external_text" in risks else "api_structured",
            renamed=tuple(renamed),
            notes=tuple(notes),
        )

    # -- internals ---------------------------------------------------------------------------

    def _gone(self, result_id: str) -> None:
        """ResultNotFound for a result of this session that was dropped,
        expired or evicted (a query names it as it does describe); an id the
        session never had stays an unknown table."""
        try:
            self.info(result_id)
        except ResultNotFound as exc:
            if exc.reason != "unknown":
                raise

    @property
    def _dir(self) -> pathlib.Path:
        return self._root.results_dir / self._key

    def _parquet(self, rid: str) -> pathlib.Path:
        return self._dir / f"{rid}.parquet"

    def _sidecar(self, rid: str) -> pathlib.Path:
        return self._dir / f"{rid}.json"

    def _new_id(self) -> str:
        while True:
            rid = "r_" + secrets.token_hex(5)
            if not self._sidecar(rid).exists() and rid not in self._created:
                return rid

    def _load(self, result_id: str) -> tuple[ResultInfo, Preview]:
        if not isinstance(result_id, str) or not RESULT_ID_RE.match(result_id):
            raise ResultNotFound(str(result_id)[:40], "unknown")
        sidecar = self._sidecar(result_id)
        try:
            data = json.loads(sidecar.read_text(encoding="utf-8"))
            info = ResultInfo.model_validate(data["info"])
            preview = Preview.model_validate(data.get("preview") or {})
        except FileNotFoundError:
            info = None
        except (ValueError, KeyError, TypeError):
            raise ResultNotFound(result_id, "evicted") from None
        now = self.now()
        if info is not None and self._parquet(result_id).exists():
            if info.expires_at <= now:
                raise ResultNotFound(result_id, "expired")
            return info, preview
        if result_id in self._dropped:
            raise ResultNotFound(result_id, "dropped")
        if result_id in self._created:
            raise ResultNotFound(result_id, "expired" if self._created[result_id] <= now else "evicted")
        raise ResultNotFound(result_id, "unknown")

    def _run(self, con: duckdb.DuckDBPyConnection, sql: str, params: Sequence[Any] = ()) -> pa.Table:
        timer = threading.Timer(self.limits.query_timeout_seconds, con.interrupt)
        timer.daemon = True
        timer.start()
        try:
            return con.execute(sql, list(params)).to_arrow_table()
        except duckdb.InterruptException:
            raise QueryRefused(
                "sql_timeout",
                f"The query ran longer than {self.limits.query_timeout_seconds:g} seconds and was stopped.",
            ) from None
        except duckdb.Error as exc:
            text = guard._first_line(str(exc))
            raise QueryRefused("sql_error", guard.scrub(text, str(self._root.cache_dir))[:500]) from None
        finally:
            timer.cancel()

    def _run_apart(self, executed: str, result_ids: Sequence[str], *, rows: int) -> pa.Table:
        """``executed`` over ``result_ids`` in a query process (``query_child``): at most ``rows`` rows and
        ``results.query_answer_limit`` bytes come back, or a ``QueryRefused`` says why not. An end of that
        process that is not the statement's (it wrote more than it may, or failed without an answer) is a
        ``RuntimeError``: the server's fault, not the query's."""
        limits = self.limits
        spec = {
            "tables": [[rid, str(self._parquet(rid))] for rid in result_ids],
            "sql": executed,
            "threads": QUERY_THREADS,
            "memory_limit": limits.query_memory_limit,
            "timeout": limits.query_timeout_seconds,
            "max_rows": rows,
            "max_bytes": limits.query_answer_bytes,
            "batch_rows": QUERY_CHILD_BATCH_ROWS,
            "address_space": size_bytes(limits.query_memory_limit)
            + 2 * limits.query_answer_bytes
            + QUERY_CHILD_SLACK_BYTES,
            "path": [p for p in sys.path if p],
        }
        ran = _ask_child(
            spec,
            timeout=limits.query_timeout_seconds + QUERY_CHILD_GRACE_SECONDS,
            most=limits.query_answer_bytes + 2**20,  # the answer, its framing and the line before it
        )
        if ran.over:
            raise RuntimeError("the query process wrote more than an answer may hold")
        if ran.code is None:
            raise QueryRefused("sql_timeout", self._too_slow())
        if ran.code != 0:
            if ran.code in _DIED_OF_MEMORY:
                raise QueryRefused("sql_out_of_memory", self._out_of_memory(""))
            raise RuntimeError(f"the query process failed (exit {ran.code})")
        end = ran.out.find(b"\n")
        answer = json.loads(bytes(ran.out[:end])) if end >= 0 else {}
        error = answer.get("error")
        if error is not None:
            kind = error.get("kind")
            text = guard.scrub(guard._first_line(str(error.get("message", ""))), str(self._root.cache_dir))
            if kind == "timeout":
                raise QueryRefused("sql_timeout", self._too_slow())
            if kind == "too_large":
                raise QueryRefused(
                    "sql_answer_too_large",
                    f"The answer is larger than results.query_answer_limit ({limits.query_answer_limit}): "
                    f"{int(error['rows']):,} row(s) read held {int(error['bytes']):,} bytes in memory, so the "
                    "query was stopped. Select fewer columns or rows, cut long text (left(col, 200)), or "
                    "aggregate.",
                )
            if kind == "memory":
                raise QueryRefused("sql_out_of_memory", self._out_of_memory(text[:300]))
            if kind == "duckdb":
                raise QueryRefused("sql_error", text[:500])
            raise RuntimeError(f"the query process failed ({error.get('type', kind)})")
        if "ok" not in answer:
            raise RuntimeError("the query process ended without an answer")
        return pa.ipc.open_stream(pa.py_buffer(memoryview(ran.out)[end + 1 :])).read_all()

    def _too_slow(self) -> str:
        return f"The query ran longer than {self.limits.query_timeout_seconds:g} seconds and was stopped."

    def _out_of_memory(self, detail: str) -> str:
        said = f" ({detail})" if detail else ""
        return (
            f"The query ran out of memory and was stopped{said}: it may use results.query_memory_limit "
            f"({self.limits.query_memory_limit}) in DuckDB. Select fewer rows or columns, cut long text "
            "(left(col, 200)), or aggregate."
        )

    def _columns(
        self,
        table: pa.Table,
        cls: type[CanonicalModel] | None,
        units: Mapping[str, str],
        sources: Mapping[str, str],
        roles: Mapping[str, str],
    ) -> tuple[pa.Table, list[ColumnInfo]]:
        if cls is not None:
            from .arrow import arrow_schema

            schema = arrow_schema(cls)
            if table.column_names == schema.names:
                with contextlib.suppress(pa.ArrowInvalid, pa.ArrowNotImplementedError):
                    table = table.cast(schema)
                if table.schema.equals(schema):
                    infos = column_infos(cls)
                    return table, [
                        c.model_copy(update={"unit": units[c.name]}) if c.name in units else c for c in infos
                    ]
            return table, column_infos_for(table.schema, cls, units, sources, roles)
        return table, column_infos_from_schema(table.schema, units, sources, roles)

    def _summarise(
        self, table: pa.Table, columns: list[ColumnInfo], time_column: str | None, group_column: str | None
    ) -> tuple[list[ColumnInfo], Preview]:
        con = connect(self.limits)
        try:
            lock_down(con)
            con.register("t", table)
            parts = []
            for i, c in enumerate(columns):
                ident = sql_ident(c.name)
                parts.append(f"count(*) - count({ident}) AS n{i}")
                if not c.type.startswith(_NESTED_PREFIXES) and not c.type.endswith("]"):
                    parts.append(f"min({ident}) AS lo{i}, max({ident}) AS hi{i}")
            stats = (
                con.execute(f"SELECT {', '.join(parts)} FROM t").to_arrow_table().to_pylist()[0]
                if parts
                else {}
            )
            out = []
            for i, c in enumerate(columns):
                lo, hi = json_safe(stats.get(f"lo{i}")), json_safe(stats.get(f"hi{i}"))
                if isinstance(lo, str):
                    lo = lo[:64]
                if isinstance(hi, str):
                    hi = hi[:64]
                if isinstance(lo, (dict, list)):
                    lo = hi = None
                out.append(c.model_copy(update={"nulls": int(stats.get(f"n{i}", 0)), "min": lo, "max": hi}))
            preview = self._preview(con, out, time_column, group_column, table.num_rows)
        finally:
            con.close()
        return out, preview

    def _preview(
        self,
        con: duckdb.DuckDBPyConnection,
        columns: list[ColumnInfo],
        time_column: str | None,
        group_column: str | None,
        n: int,
    ) -> Preview:
        def rows(sql: str) -> list[dict[str, Any]]:
            out = []
            for r in con.execute(sql).to_arrow_table().to_pylist():
                d = {k: truncate_strings(json_safe(v)) for k, v in r.items() if k != "_ord"}
                if d.get("absent") is None:
                    d.pop("absent", None)
                out.append(d)
            return out

        cols = ", ".join(sql_ident(c.name) for c in columns)
        if time_column:
            t = sql_ident(time_column)
            g = sql_ident(group_column) if group_column else None
            asc = f"{t} ASC NULLS LAST" + (f", {g} ASC" if g else "")
            desc = f"{t} DESC NULLS LAST" + (f", {g} DESC" if g else "")
            first = rows(f"SELECT {cols} FROM t ORDER BY {asc} LIMIT {PREVIEW_ROWS}")
            last = rows(f"SELECT {cols} FROM t ORDER BY {desc} LIMIT {PREVIEW_ROWS}")[::-1]
        else:
            first = rows(f"SELECT {cols} FROM t LIMIT {PREVIEW_ROWS}")
            start = max(0, n - PREVIEW_ROWS)
            last = rows(f"SELECT {cols} FROM t LIMIT {PREVIEW_ROWS} OFFSET {start}")
        span_start = span_end = None
        by_name = {c.name: c for c in columns}
        # The span is of UTC instants: a naive TIMESTAMP's values name no zone (its min and max are in columns).
        if time_column and by_name[time_column].type == "TIMESTAMP WITH TIME ZONE":
            span_start, span_end = by_name[time_column].min, by_name[time_column].max
        groups_count, groups_sample = None, []
        if group_column:
            g = sql_ident(group_column)
            groups_count = (
                con.execute(f"SELECT count(DISTINCT {g}) AS n FROM t").to_arrow_table().to_pylist()[0]["n"]
            )
            groups_sample = [
                str(json_safe(r["g"]))
                for r in con.execute(
                    f"SELECT DISTINCT {g} AS g FROM t WHERE {g} IS NOT NULL ORDER BY 1 LIMIT {GROUPS_SAMPLE}"
                )
                .to_arrow_table()
                .to_pylist()
            ]
        return Preview(
            time_column=time_column,
            group_column=group_column,
            time_span_start=span_start,
            time_span_end=span_end,
            groups_count=groups_count,
            groups_sample=groups_sample,
            first_rows=first,
            last_rows=last,
        )


@dataclass
class _Ran:
    """How a query process ended: its exit code (None: stopped at the deadline), what it wrote, and whether it
    wrote more than it may (it was stopped then)."""

    code: int | None
    out: bytearray
    over: bool = False


def _ask_child(spec: Mapping[str, Any], *, timeout: float, most: int) -> _Ran:
    """Start a query process (``QUERY_CHILD``) with this interpreter, hand it ``spec``, read what it writes
    until it ends or ``timeout`` seconds pass. At most ``most`` bytes are read: a process that writes more,
    or runs past the deadline, is killed."""
    env = {**{name: os.environ[name] for name in _CHILD_ENV if name in os.environ}, **_CHILD_MALLOC}
    proc = subprocess.Popen(  # noqa: S603 - this interpreter and this package's own file, no shell
        [sys.executable, "-I", "-B", "-P", str(QUERY_CHILD)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        close_fds=True,
    )
    ran = _Ran(code=None, out=bytearray())

    def read() -> None:
        while block := proc.stdout.read1(2**16):  # type: ignore[union-attr]
            if len(ran.out) + len(block) > most:
                ran.over = True
                proc.kill()
                return
            ran.out.extend(block)

    deadline = time.monotonic() + timeout
    reader = threading.Thread(target=read, name="marketlens-query-child", daemon=True)
    try:
        reader.start()
        with contextlib.suppress(OSError):  # it may have ended already: its exit code says why
            proc.stdin.write(json.dumps(spec).encode("utf-8"))  # type: ignore[union-attr]
            proc.stdin.close()  # type: ignore[union-attr]
        reader.join(max(0.0, deadline - time.monotonic()))
        try:
            ran.code = None if reader.is_alive() else proc.wait(max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            ran.code = None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        reader.join()
        with contextlib.suppress(OSError):  # closed above, unless the write failed
            proc.stdin.close()  # type: ignore[union-attr]
        proc.stdout.close()  # type: ignore[union-attr]
    return ran
