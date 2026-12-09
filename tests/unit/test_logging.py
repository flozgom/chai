"""Logging contract (docs/specs/architecture.md, "Logging"; plan 004). FakeTransport through Client,
so every statement passes through LoggingTransport exactly as in production."""

from __future__ import annotations

import io
import logging
import re
import subprocess
import sys
import textwrap
from collections.abc import Mapping
from typing import Any

import pytest

from chai import ClickHouseConnectionError, Client, ClientConfig, IngestError, QueryError
from chai.transport import RawResult
from conftest import FakeTransport

UUID4 = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
COLS = ("name", "type", "default_kind")
DEBUG, INFO, WARNING = logging.DEBUG, logging.INFO, logging.WARNING


def describe(fake: FakeTransport, *cols: tuple[str, str]) -> None:
    fake.respond("system.columns", RawResult(COLS, ("String",) * 3, [(n, t, "") for n, t in cols]))


def chai_records(caplog: pytest.LogCaptureFixture, name: str | None = None) -> list[Any]:
    return [
        r for r in caplog.records if r.name.startswith("chai") and (name is None or r.name == name)
    ]


def extras(record: logging.LogRecord) -> dict[str, Any]:
    return {k: v for k, v in vars(record).items() if k.startswith("chai_")}


def searchable_table(fake: FakeTransport) -> None:
    describe(fake, ("id", "Int64"), ("category", "String"), ("embedding", "Array(Float32)"))
    fake.respond("notEmpty", RawResult(("length(embedding)",), ("UInt64",), [(3,)]))
    fake.respond(
        "cosineDistance",
        RawResult(
            ("id", "category", "__chai_distance"),
            ("Int64", "String", "Float64"),
            [(1, "a", 0.0), (2, "b", float("nan"))],
        ),
    )


# -- 1. silent by default ---------------------------------------------------------------------


def test_silent_when_the_application_configures_no_logging() -> None:
    script = textwrap.dedent(
        """
        import logging, sys
        from chai import Client
        from chai.transport import RawResult

        class T:
            def query(self, sql, params=None, settings=None):
                return RawResult((), (), [])
            def command(self, sql, params=None, settings=None):
                pass
            def insert(self, table, rows, names, types, settings=None):
                pass
            def close(self):
                pass

        if sys.argv[1] == "strip":  # prove a WARNING really is emitted
            logging.getLogger("chai").handlers.clear()
        Client(transport=T()).ingest("t", [{"x": 1}, {"x": "a"}])  # mixed types: WARNING
        print("done")
        """
    )
    quiet = subprocess.run(
        [sys.executable, "-c", script, "keep"], capture_output=True, text=True, check=True
    )
    assert quiet.stdout.strip() == "done" and quiet.stderr == ""
    loud = subprocess.run(
        [sys.executable, "-c", script, "strip"], capture_output=True, text=True, check=True
    )
    assert "mixed types" in loud.stderr  # logging.lastResort printed it
    handlers = logging.getLogger("chai").handlers
    assert len(handlers) == 1 and isinstance(handlers[0], logging.NullHandler)


# -- 2. query_id -------------------------------------------------------------------------------


def test_every_statement_gets_a_fresh_query_id(fake: FakeTransport, client: Client) -> None:
    fake.respond("SELECT 1", RawResult(("v",), ("Int8",), [(1,)]))
    res = client.query("SELECT 1 AS v")
    client.ingest("t", [{"id": 1}])  # describe (query), CREATE (command), insert
    client.drop_table("t")  # command
    ids = [c.query_id for c in fake.calls if c.query_id is not None]
    assert len(ids) == len(fake.calls) == 5
    assert {c.method for c in fake.calls} == {"query", "command", "insert"}
    assert all(UUID4.match(i) for i in ids) and len(set(ids)) == len(ids)
    assert res.stats["query_id"] == fake.calls[0].query_id


def test_callers_settings_are_not_mutated(fake: FakeTransport, client: Client) -> None:
    settings: Mapping[str, Any] = {"readonly": 2}
    client._transport.query("SELECT 1", None, settings)
    assert settings == {"readonly": 2}
    sent = fake.calls[-1]
    assert sent.settings == {"readonly": 2} and UUID4.match(sent.query_id or "")


# -- 3. levels per operation ------------------------------------------------------------------


def test_query_logs_two_statement_lines_and_one_outcome(
    fake: FakeTransport, client: Client, caplog: pytest.LogCaptureFixture
) -> None:
    fake.respond("SELECT v", RawResult(("v",), ("Int8",), [(1,), (2,), (3,)]))
    with caplog.at_level(DEBUG, logger="chai"):
        res = client.query("SELECT v FROM t WHERE x = {x:Int8}", {"x": 1}, max_rows=2)
    t, q = chai_records(caplog, "chai.transport"), chai_records(caplog, "chai.query")
    assert all(r.levelno == DEBUG for r in chai_records(caplog))
    assert len(t) == 2 and len(q) == 1
    qid = res.stats["query_id"]
    assert [r.chai_query_id for r in t] == [qid, qid] and all(r.chai_op == "query" for r in t)
    assert "SELECT v FROM t WHERE x = {x:Int8}" in t[0].getMessage()
    assert "params=['x']" in t[0].getMessage() and "max_result_rows" in t[0].getMessage()
    assert t[1].chai_rows == 3 and t[1].chai_elapsed_ms >= 0
    assert q[0].chai_op == "query" and q[0].chai_query_id == qid and q[0].chai_rows == 2
    assert "truncated" in q[0].getMessage() and "max_rows" in q[0].getMessage()


def test_search_logs_dimension_hits_and_dropped(
    fake: FakeTransport, client: Client, caplog: pytest.LogCaptureFixture
) -> None:
    searchable_table(fake)
    with caplog.at_level(DEBUG, logger="chai"):
        res = client.search("docs", [1.0, 0.0, 0.0], k=5, filters={"category": ["a", "b"]})
    assert all(r.levelno == DEBUG for r in chai_records(caplog))
    assert len(chai_records(caplog, "chai.transport")) == 6  # describe, probe, main: before+after
    s = [r.getMessage() for r in chai_records(caplog, "chai.search")]
    assert any("dimension 3" in m for m in s)
    final = next(m for m in s if "hits" in m)
    assert f"{len(res.hits)} hits" in final and "1 dropped" in final and "category" in final


def test_ingest_levels(
    fake: FakeTransport, client: Client, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(DEBUG, logger="chai"):
        client.ingest("t", [{"id": 1, "v": 1}, {"id": 2, "v": "x"}], batch_size=1)
        client.drop_table("t")
    ing = chai_records(caplog, "chai.ingest")
    info = [r.getMessage() for r in ing if r.levelno == INFO]
    assert any("CREATE TABLE" in m and "t" in m for m in info)
    assert any("wrote 2 of 2 rows (0 rejected)" in m for m in info)
    assert any("DROP TABLE" in m for m in info)
    warns = [r for r in ing if r.levelno == WARNING and "mixed types" in r.getMessage()]
    assert warns and all(r.chai_op == "ingest" for r in warns)  # gate finding RV-1
    assert all(r.chai_op for r in chai_records(caplog))  # every record carries chai_op
    chunks = [r for r in ing if r.levelno == DEBUG and "chunk" in r.getMessage()]
    assert len(chunks) == 2 and all(r.chai_op == "ingest" for r in chunks)
    inserts = [r for r in chai_records(caplog, "chai.transport") if r.chai_op == "insert"]
    assert len(inserts) == 4 and all(r.levelno == DEBUG for r in inserts)


# -- 4. never values --------------------------------------------------------------------------


class _Failing(FakeTransport):
    """Raises a server-like error, whose text echoes a value, for SQL containing BOOM."""

    def query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        settings: Mapping[str, Any] | None = None,
    ) -> RawResult:
        if "BOOM" in sql:
            raise QueryError(
                "Code: 27. DB::Exception: Cannot parse input: 'SENTINEL-ERR' (CANNOT_PARSE_INPUT)",
                sql=sql,
                code=27,
            )
        return super().query(sql, params, settings)


def test_values_never_reach_the_logs(caplog: pytest.LogCaptureFixture) -> None:
    fake = _Failing()
    client = Client(ClientConfig(password="SENTINEL-PW"), transport=fake)
    sentinels = [
        "SENTINEL-PARAM",
        "SENTINEL-ROW",
        "SENTINEL-FILTER",
        "SENTINEL-PW",
        "SENTINEL-ERR",
        "0.987654321",
    ]
    with caplog.at_level(DEBUG, logger="chai"):
        fake.respond("SELECT v", RawResult(("v",), ("String",), [("SENTINEL-ROW",)]))
        client.query("SELECT v FROM t WHERE v = {v:String}", {"v": "SENTINEL-PARAM"})
        client.ingest("t", [{"id": 1, "note": "SENTINEL-ROW", "emb": [0.987654321, 0.5]}])
        describe(fake, ("id", "Int64"), ("note", "String"))
        client.ingest("t", [{"id": 2, "note": "SENTINEL-ROW"}])
        searchable_table(fake)
        client.search("docs", [0.987654321, 0.1, 0.2], filters={"category": "SENTINEL-FILTER"})
        with pytest.raises(QueryError):
            client.query("SELECT BOOM")
    recs = chai_records(caplog)
    assert recs
    for r in recs:
        text = r.getMessage() + " " + repr(extras(r))
        for s in sentinels:
            assert s not in text, (s, r.name, text)
        assert r.exc_info is None
    failed = [r.getMessage() for r in recs if "failed" in r.getMessage()]
    assert failed and "27" in failed[0] and "CANNOT_PARSE_INPUT" in failed[0]


# -- 5. no behaviour change -------------------------------------------------------------------


def _scenario(fake: FakeTransport) -> list[Any]:
    client = Client(transport=fake)
    fake.respond("SELECT v", RawResult(("v",), ("Int8",), [(1,), (2,)]))
    q = client.query("SELECT v FROM t", max_rows=1)
    searchable_table(fake)
    s = client.search("docs", [1.0, 0.0, 0.0])
    i = client.ingest("t", [{"id": 1}])
    qd = q.to_json()
    return [qd.replace(q.stats["query_id"], "<id>"), s, i]


def test_results_identical_with_logging_off_and_at_debug(caplog: pytest.LogCaptureFixture) -> None:
    off = _scenario(FakeTransport())
    with caplog.at_level(DEBUG, logger="chai"):
        on = _scenario(FakeTransport())
    assert chai_records(caplog) and on == off


def test_a_failing_handler_does_not_change_the_call(fake: FakeTransport, client: Client) -> None:
    class Broken(io.StringIO):
        def write(self, s: str) -> int:
            raise OSError("disk full")

    handler = logging.StreamHandler(Broken())
    chai = logging.getLogger("chai")
    chai.addHandler(handler)
    old_level, old_raise = chai.level, logging.raiseExceptions
    chai.setLevel(DEBUG)
    logging.raiseExceptions = False  # the stdlib default in production code paths
    try:
        fake.respond("SELECT", RawResult(("v",), ("Int8",), [(1,)]))
        assert client.query("SELECT v").rows == [{"v": 1}]
    finally:
        chai.removeHandler(handler)
        chai.setLevel(old_level)
        logging.raiseExceptions = old_raise


# -- 6. no ERROR, exceptions unchanged --------------------------------------------------------


def test_failures_log_debug_only_and_reraise_the_same_exception(
    caplog: pytest.LogCaptureFixture,
) -> None:
    boom_q = QueryError("Code: 62. DB::Exception: Syntax error (SYNTAX_ERROR)", code=62)
    boom_i = QueryError("Code: 53. DB::Exception: Type mismatch (TYPE_MISMATCH)", code=53)
    boom_c = ClickHouseConnectionError("cannot connect to ClickHouse at h:1")

    class Raising(FakeTransport):
        def query(self, sql: str, params: Any = None, settings: Any = None) -> RawResult:
            if "system.columns" in sql:
                return super().query(sql, params, settings)
            raise boom_c if "CONN" in sql else boom_q

        def insert(self, *a: Any, **k: Any) -> None:
            raise boom_i

    client = Client(transport=Raising())
    with caplog.at_level(DEBUG, logger="chai"):
        with pytest.raises(QueryError) as e1:
            client.query("SELECT 1")
        with pytest.raises(ClickHouseConnectionError) as e2:
            client.query("SELECT CONN")
        with pytest.raises(Exception) as e3:
            client.ingest("t", [{"id": 1}])
    assert e1.value is boom_q and e2.value is boom_c and e3.value.__cause__ is boom_i
    assert all(r.levelno < logging.ERROR for r in caplog.records)
    msgs = [r.getMessage() for r in chai_records(caplog, "chai.transport")]
    assert any("failed" in m and "62" in m and "SYNTAX_ERROR" in m for m in msgs)
    assert any("failed" in m and "53" in m and "TYPE_MISMATCH" in m for m in msgs)
    assert any("failed" in m and "ClickHouseConnectionError" in m for m in msgs)
    assert not any("h:1" in m for m in msgs)


# -- gate findings on 004 --------------------------------------------------------------------


def test_non_chai_exception_from_inner_transport_still_closes_the_trail(
    caplog: pytest.LogCaptureFixture,
) -> None:
    boom = RuntimeError("driver bug with SENTINEL-TEXT")

    class Buggy(FakeTransport):
        def query(self, sql: str, params: Any = None, settings: Any = None) -> RawResult:
            raise boom

    client = Client(transport=Buggy())
    with caplog.at_level(DEBUG, logger="chai"), pytest.raises(RuntimeError) as ei:
        client.query("SELECT 1")
    assert ei.value is boom
    msgs = [r.getMessage() for r in chai_records(caplog, "chai.transport")]
    assert any("failed" in m and "RuntimeError" in m for m in msgs)
    assert not any("SENTINEL-TEXT" in m for m in msgs)


def test_partial_ingest_failure_logs_rows_written(caplog: pytest.LogCaptureFixture) -> None:
    class FailSecondInsert(FakeTransport):
        def insert(self, *a: Any, **k: Any) -> None:
            if self.of("insert"):
                raise QueryError(
                    "Code: 241. DB::Exception: Memory limit (MEMORY_LIMIT_EXCEEDED)", code=241
                )
            super().insert(*a, **k)

    client = Client(transport=FailSecondInsert())
    with caplog.at_level(DEBUG, logger="chai"), pytest.raises(IngestError):
        client.ingest("t", [{"id": i} for i in range(3)], batch_size=1)
    info = [r.getMessage() for r in chai_records(caplog, "chai.ingest") if r.levelno == INFO]
    assert any("wrote 1 of 3 rows" in m and "failed" in m for m in info)


# -- second gate on 004 -----------------------------------------------------------------------


def test_debug_logging_never_turns_bad_input_into_a_different_error(
    fake: FakeTransport, client: Client, caplog: pytest.LogCaptureFixture
) -> None:
    """Mixed-type parameter keys: whatever happens at WARNING must happen at DEBUG too."""
    params: dict[Any, Any] = {1: 2, "a": 3}
    fake.respond("SELECT", RawResult(("v",), ("Int8",), [(1,)]))
    quiet = client.query("SELECT {a:Int32} AS v", params)
    fake.respond("SELECT", RawResult(("v",), ("Int8",), [(1,)]))
    with caplog.at_level(DEBUG, logger="chai"):
        loud = client.query("SELECT {a:Int32} AS v", params)
    assert loud.rows == quiet.rows
    assert any("params=['1', 'a']" in r.getMessage() for r in chai_records(caplog))


def test_driver_side_query_error_without_code_is_named_by_class(
    caplog: pytest.LogCaptureFixture,
) -> None:
    boom = QueryError("Bad value for column (SECRETKEY)", code=None)

    class NoCode(FakeTransport):
        def query(self, sql: str, params: Any = None, settings: Any = None) -> RawResult:
            raise boom

    with caplog.at_level(DEBUG, logger="chai"), pytest.raises(QueryError):
        Client(transport=NoCode()).query("SELECT 1")
    failed = [r.getMessage() for r in chai_records(caplog) if "failed" in r.getMessage()]
    assert failed and "QueryError" in failed[0]
    assert "SECRETKEY" not in failed[0] and "None" not in failed[0]


def test_every_ingest_call_logs_its_outcome_with_consistent_counts(
    fake: FakeTransport, client: Client, caplog: pytest.LogCaptureFixture
) -> None:
    describe(fake, ("id", "Int64"))
    with caplog.at_level(INFO, logger="chai"):
        client.ingest("t", [])  # existing table, empty batch
    assert any("wrote 0 of 0 rows (0 rejected)" in r.getMessage() for r in chai_records(caplog))
    caplog.clear()

    class FailSecond(FakeTransport):
        def insert(self, *a: Any, **k: Any) -> None:
            if self.of("insert"):
                raise QueryError("Code: 241. DB::Exception: x (MEMORY_LIMIT_EXCEEDED)", code=241)
            super().insert(*a, **k)

    failing = FailSecond()
    describe(failing, ("id", "Int64"))
    records = [{"id": 1}, {"id": "bad"}, {"id": 2}, {"id": 3}]  # 1 rejected, 3 valid, 4 received
    with caplog.at_level(INFO, logger="chai"), pytest.raises(IngestError):
        Client(transport=failing).ingest("t", records, on_invalid="skip", batch_size=1)
    info = [r.getMessage() for r in chai_records(caplog) if r.levelno == INFO]
    assert any("wrote 1 of 4 rows (1 rejected), then chunk 2/3 failed" in m for m in info), info


@pytest.mark.parametrize(
    "params",
    [[("a", "SENTINEL-PAIR")], ["SENTINEL-LIST"], ("SENTINEL-TUPLE",)],
)
def test_non_mapping_params_never_leak_values(
    fake: FakeTransport, client: Client, caplog: pytest.LogCaptureFixture, params: Any
) -> None:  # third gate on 004
    fake.respond("SELECT", RawResult(("v",), ("Int8",), [(1,)]))
    with caplog.at_level(DEBUG, logger="chai"):
        client.query("SELECT {a:String} AS v", params)
    text = " ".join(r.getMessage() + repr(extras(r)) for r in chai_records(caplog))
    assert "SENTINEL" not in text
    assert f"params=<{type(params).__name__}>" in text
