"""fed_fomc_meetings, fed_fomc_statements, fed_fomc_projections,
fed_fomc_minutes, fed_beige_book, fed_reference_rates, treasury_yield_curve,
treasury_auctions, treasury_debt, treasury_tga and fed_z1 against synthetic
Federal Reserve, NY Fed, Treasury and FiscalData payloads (the Z.1 release's
per-table CSV ZIP, table mapping and release-dates page are built here, in the
Board's layout, with invented values). Every source here is keyless."""

from __future__ import annotations

import io
import zipfile
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from data_harness import NOW, call, check_golden, context, fixture_text, freeze_clocks, refused

FED = r"www\.federalreserve\.gov"
FISCAL = r"api\.fiscaldata\.treasury\.gov/services/api/fiscal_service"


def fomc_routes(upstream):
    upstream.text_file(rf"{FED}/monetarypolicy/fomccalendars\.htm", "fomc.calendar.html")
    for d in ("20260729", "20260916"):
        upstream.text_file(rf"{FED}/newsevents/pressreleases/monetary{d}a\.htm", f"fomc.statement__{d}.html")


def test_fed_fomc_meetings_golden(tmp_path, upstream, frozen_clock):
    fomc_routes(upstream)
    out = call("fed_fomc_meetings", context(tmp_path))
    doc = check_golden(out, "fed_fomc_meetings")
    assert [(r["start_date"], r["end_date"], r["has_projection"]) for r in doc["rows"]] == [
        ("2026-01-27", "2026-01-28", False),
        ("2026-03-17", "2026-03-18", True),
        ("2026-07-28", "2026-07-29", False),
        ("2026-09-15", "2026-09-16", True),
        ("2026-12-08", "2026-12-09", True),
        ("2027-01-26", "2027-01-27", False),
    ]  # the notation vote is not a meeting
    # forward known: an as_of before the capture sees nothing
    assert call("fed_fomc_meetings", context(tmp_path), as_of="2026-01-01").rows == []


def test_fed_fomc_meetings_skip_a_meeting_the_calendar_no_longer_lists(tmp_path, upstream, monkeypatch):
    """marketlens-data stores a meeting a later calendar page no longer lists in
    its year again, with status "removed" (moved or cancelled), and it stays the
    latest row of its key: it is no meeting from that capture on, and was one
    before it (audit #228)."""
    fomc_routes(upstream)
    freeze_clocks(monkeypatch)
    call("fed_fomc_meetings", context(tmp_path))
    upstream.add(
        rf"{FED}/monetarypolicy/fomccalendars\.htm",
        fixture_text("fomc.calendar.html").replace(">8-9*<", ">15-16*<"),
    )
    later = NOW + timedelta(hours=1)
    freeze_clocks(monkeypatch, later)
    out = call("fed_fomc_meetings", context(tmp_path, settings={"ttl_hours": 0}, now=later))

    def december(rows):
        return [(r.start_date.isoformat(), r.end_date.isoformat()) for r in rows if r.start_date.month == 12]

    assert december(out.rows) == [("2026-12-15", "2026-12-16")]
    assert len(out.rows) == 6
    before = call(
        "fed_fomc_meetings",
        context(tmp_path, settings={"mode": "local"}, now=later),
        as_of=(NOW + timedelta(minutes=30)).isoformat(),
    )
    assert december(before.rows) == [("2026-12-08", "2026-12-09")]


def test_fed_fomc_statements_golden(tmp_path, upstream):
    fomc_routes(upstream)
    out = call("fed_fomc_statements", context(tmp_path), start="2026-01-01")
    doc = check_golden(out, "fed_fomc_statements")
    # 2:00 p.m. Washington time: 18:00 UTC in summer (marketlens-data stamped 19:00 UTC
    # year-round until 2026-11-25)
    assert [(r["meeting_date"], r["knowledge_time"]) for r in doc["rows"]] == [
        ("2026-09-16", "2026-09-16T18:00:00Z"),
        ("2026-07-29", "2026-07-29T18:00:00Z"),
    ]
    # the decided target range, as fractions like fed_reference_rates' target_from/target_to
    assert [(r["range_low"], r["range_high"]) for r in doc["rows"]] == [
        (0.04, 0.0425),
        (0.0425, 0.045),
    ]
    assert "lower the target range" in doc["rows"][0]["text"]
    assert "For media inquiries" not in doc["rows"][0]["text"]
    bare = call("fed_fomc_statements", context(tmp_path), include_text=False)
    assert all(r.text is None and r.absent == {"text": "withheld"} for r in bare.rows)
    assert len(bare.rows) == 2
    # a statement is not knowable before 2 p.m. Washington time on the meeting's last day
    early = call("fed_fomc_statements", context(tmp_path), as_of="2026-09-16T17:59:59Z")
    assert [r.meeting_date.isoformat() for r in early.rows] == ["2026-07-29"]


def test_fed_reference_rates_golden(tmp_path, upstream):
    route = upstream.json_file(
        r"markets\.newyorkfed\.org/api/rates/all/search\.json", "nyfed.reference_rates.json"
    )
    out = call("fed_reference_rates", context(tmp_path))
    doc = check_golden(out, "fed_reference_rates")
    assert upstream.params(0) == {"startDate": "2016-03-01"}  # marketlens-data's first-fetch floor
    effr = next(r for r in doc["rows"] if r["rate_type"] == "EFFR")
    assert (effr["rate"], effr["volume_usd"], effr["target_from"], effr["target_to"]) == (
        0.0433,
        89000000000.0,
        0.0425,
        0.045,
    )
    sofr_old = next(r for r in doc["rows"] if r["date"] == "2026-09-30")
    assert sofr_old["volume_usd"] is None and sofr_old["absent"]["volume_usd"] == "no_data"
    assert {r["rate_type"] for r in doc["rows"]} == {"SOFR", "EFFR", "OBFR", "TGCR", "BGCR"}
    only = call("fed_reference_rates", context(tmp_path), rate_types=["SOFR"])
    assert {r.rate_type for r in only.rows} == {"SOFR"} and route.hits == 1  # second call read the store
    # published the next business day: the 2026-10-01 rates were not knowable on 2026-10-02 at noon
    noon = call("fed_reference_rates", context(tmp_path), as_of="2026-10-02T12:00:00Z")
    assert {r.date.isoformat() for r in noon.rows} == {"2026-09-30"}


def treasury_routes(upstream):
    def respond(request):
        year = request.url.path.rsplit("/", 2)[-2]
        return fixture_text(f"treasury.yield_curve__{year}.csv")

    upstream.add(
        r"home\.treasury\.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates\.csv/\d{4}/all",
        respond,
    )


def test_treasury_yield_curve_golden(tmp_path, upstream):
    treasury_routes(upstream)
    out = call("treasury_yield_curve", context(tmp_path), tenors=["1.5M", "3M", "10Y"])
    doc = check_golden(out, "treasury_yield_curve")
    assert [(r["date"], r["tenor"], r["rate"], r["tenor_label"]) for r in doc["rows"]] == [
        ("2026-09-30", "1.5M", 0.041, None),
        ("2026-09-30", "3M", 0.0406, "3 Mo"),
        ("2026-09-30", "10Y", 0.0397, "10 Yr"),
        ("2026-10-01", "1.5M", 0.0409, None),
        ("2026-10-01", "3M", 0.0405, "3 Mo"),
        ("2026-10-01", "10Y", 0.0395, "10 Yr"),
    ]
    assert doc["rows"][0]["absent"] == {"tenor_label": "not_applicable"}


def test_treasury_yield_curve_spans_years_and_caps_the_window(tmp_path, upstream):
    treasury_routes(upstream)
    out = call(
        "treasury_yield_curve", context(tmp_path), start="2025-12-15", end="2026-01-10", tenors=["1.5M"]
    )
    assert [(r.date.isoformat(), r.rate) for r in out.rows] == [("2026-01-05", None)]
    assert out.rows[0].absent == {"rate": "no_data", "tenor_label": "not_applicable"}
    years = sorted(r.url.path.rsplit("/", 2)[-2] for r in upstream.requests)
    assert years == ["2025", "2026"]
    err = refused("treasury_yield_curve", context(tmp_path), start="2010-01-01", end="2026-01-01")
    assert (err.code, err.message) == (
        "data_window",
        "treasury_yield_curve accepts at most 3660 days between start and end (got 5844).",
    )


def test_treasury_auctions_golden(tmp_path, upstream):
    upstream.json_file(rf"{FISCAL}/v1/accounting/od/auctions_query", "fiscaldata.auctions.json")
    out = call("treasury_auctions", context(tmp_path))
    doc = check_golden(out, "treasury_auctions")
    assert [(r["cusip"], r["security"], r["security_type"]) for r in doc["rows"]] == [
        ("912797SX6", "13-Week Bill", "Bill"),
        ("912797SY4", "6-Day CMB", "Bill"),
        ("91282CND9", "2-Year FRN", "Note"),
        ("91282CNB3", "9-Year 10-Month TIPS", "Note"),
        ("91282CNA5", "10-Year Note", "Note"),
    ]
    bill = doc["rows"][0]
    assert (bill["offering_amount"], bill["high_discount_rate"], bill["bid_to_cover"]) == (
        75000000000.0,
        0.0405,
        2.85,
    )
    assert bill["absent"] == {"high_yield": "no_data", "interest_rate": "no_data"}


def test_treasury_auctions_filter_by_class(tmp_path, upstream):
    # FiscalData types every auction Bill, Note or Bond: a TIPS is flagged inflation-indexed, an FRN's
    # results state no high yield (it auctions a discount margin), a CMB's term is in days
    upstream.json_file(rf"{FISCAL}/v1/accounting/od/auctions_query", "fiscaldata.auctions.json")
    ctx = context(tmp_path)
    found = {
        kind: [
            r.cusip for r in call("treasury_auctions", ctx, security_types=[kind], start="2024-01-01").rows
        ]
        for kind in ("Bill", "CMB", "Note", "FRN", "TIPS", "Bond")
    }
    assert found == {
        "Bill": ["912797SX6"],
        "CMB": ["912797SY4"],
        "Note": ["91282CNA5"],
        "FRN": ["91282CND9"],
        "TIPS": ["91282CNB3"],
        "Bond": ["91282CKA8"],
    }


def test_treasury_debt_golden(tmp_path, upstream):
    upstream.json_file(rf"{FISCAL}/v2/accounting/od/debt_to_penny", "fiscaldata.debt_to_penny.json")
    out = call("treasury_debt", context(tmp_path))
    doc = check_golden(out, "treasury_debt")
    assert [(r["date"], r["total_debt"]) for r in doc["rows"]] == [
        ("2026-09-29", 37480000000000.0),
        ("2026-09-30", 37500000000000.0),
    ]


def test_treasury_tga_golden(tmp_path, upstream):
    upstream.json_file(rf"{FISCAL}/v1/accounting/dts/operating_cash_balance", "fiscaldata.tga_balance.json")
    out = call("treasury_tga", context(tmp_path))
    doc = check_golden(out, "treasury_tga")
    assert [(r["date"], r["closing_balance"]) for r in doc["rows"]] == [
        ("2026-09-29", 830500000000.0),
        ("2026-09-30", 850123456000.0),
    ]  # $ millions as published, multiplied out
    older = call("treasury_tga", context(tmp_path), start="2022-01-01", end="2022-12-31")
    assert [(r.account_type, r.closing_balance) for r in older.rows] == [
        ("Federal Reserve Account", 350000000000.0)
    ]


@pytest.mark.parametrize(
    "tool", ["treasury_debt", "treasury_tga", "treasury_auctions", "fed_reference_rates"]
)
def test_start_after_end_is_refused(tmp_path, tool):
    err = refused(tool, context(tmp_path), start="2026-02-01", end="2026-01-01")
    assert err.code == "invalid_arguments"


# --- the FOMC's projections, minutes and Beige Book ------------------------------------------
# A later clock than the harness's NOW: the September SEP, its minutes (released 2026-10-07)
# and the October Beige Book (2026-10-14) are all out by then.

LATE = datetime(2026, 10, 26, 20, 0, tzinfo=UTC)
DISTRICT_NAMES = {
    "new-york": "New York",
    "st-louis": "St. Louis",
    "kansas-city": "Kansas City",
    "san-francisco": "San Francisco",
}


def fomc_document_routes(upstream):
    upstream.text_file(rf"{FED}/monetarypolicy/fomccalendars\.htm", "fomc.calendar_documents.html")
    upstream.text_file(rf"{FED}/monetarypolicy/fomcprojtabl20260916\.htm", "fomc.projections__20260916.html")
    upstream.text_file(rf"{FED}/monetarypolicy/fomcminutes20260916\.htm", "fomc.minutes__20260916.html")
    upstream.text_file(rf"{FED}/monetarypolicy/publications/beige-book-default\.htm", "fomc.beige_book.html")

    def district(request):
        slug = request.url.path.split("beigebook202610-", 1)[1].removesuffix(".htm")
        name = DISTRICT_NAMES.get(slug, slug.capitalize())
        return fixture_text("fomc.beige_book_district__202610.html").replace("{NAME}", name)

    upstream.add(rf"{FED}/monetarypolicy/beigebook202610-[a-z-]+\.htm", district)
    upstream.text_file(
        rf"{FED}/monetarypolicy/beigebook202610-summary\.htm", "fomc.beige_book_summary__202610.html"
    )


def test_fed_fomc_projections_golden(tmp_path, upstream):
    fomc_document_routes(upstream)
    ctx = context(tmp_path, now=LATE)
    out = call("fed_fomc_projections", ctx, start="2026-09-01")
    doc = check_golden(out, "fed_fomc_projections")
    paths = [r.url.path for r in upstream.requests]
    assert paths == [
        "/monetarypolicy/fomccalendars.htm",
        "/monetarypolicy/fomcprojtabl20260916.htm",
        "/monetarypolicy/fomccalendars.htm",
    ], "the window's SEP, not June's"
    ff = next(
        r
        for r in doc["rows"]
        if r["kind"] == "summary" and r["variable"] == "fed_funds_rate" and r["horizon"] == "2026"
    )
    assert (ff["median"], ff["central_tendency_low"], ff["range_high"]) == (0.041, 0.041, 0.044)
    assert ff["absent"] == {"midpoint": "not_applicable", "participants": "not_applicable"}
    dots = [(r["horizon"], r["midpoint"], r["participants"]) for r in doc["rows"] if r["kind"] == "dots"]
    assert dots[:3] == [("2026", 0.04375, 4), ("2026", 0.04125, 12), ("2026", 0.03875, 2)]
    assert all(r["knowledge_time"] == "2026-09-16T18:00:00Z" for r in doc["rows"])
    core = [r for r in doc["rows"] if r["variable"] == "core_pce_inflation"]
    assert [r["horizon"] for r in core] == ["2026", "2027"], "no longer-run core PCE"
    only = call("fed_fomc_projections", ctx, start="2026-09-01", kind="dots")
    assert {r.kind for r in only.rows} == {"dots"}
    gdp = call("fed_fomc_projections", ctx, start="2026-09-01", kind="summary", variables=["gdp_growth"])
    assert [(r.horizon, r.median) for r in gdp.rows] == [
        ("2026", 0.023),
        ("2027", 0.024),
        ("longer_run", 0.02),
    ]
    early = call("fed_fomc_projections", ctx, start="2026-09-01", as_of="2026-09-16T17:59:00Z")
    assert early.rows == []


def test_fed_fomc_minutes_golden(tmp_path, upstream):
    fomc_document_routes(upstream)
    ctx = context(tmp_path, now=LATE)
    out = call("fed_fomc_minutes", ctx, start="2026-09-01")
    doc = check_golden(out, "fed_fomc_minutes")
    (row,) = doc["rows"]
    assert (row["meeting_date"], row["release_date"], row["knowledge_time"]) == (
        "2026-09-16",
        "2026-10-07",
        "2026-10-07T18:00:00Z",
    )
    assert row["text"].startswith("September 15–16, 2026") and "Return to text" not in row["text"]
    bare = call("fed_fomc_minutes", ctx, start="2026-09-01", include_text=False)
    assert bare.rows[0].text is None and bare.rows[0].absent == {"text": "withheld"}
    # released three weeks after the meeting, never stamped at the meeting
    assert call("fed_fomc_minutes", ctx, start="2026-09-01", as_of="2026-10-01").rows == []


def test_fed_beige_book_golden(tmp_path, upstream):
    fomc_document_routes(upstream)
    ctx = context(tmp_path, now=LATE)
    out = call("fed_beige_book", ctx, start="2026-10-01", districts=["national_summary", "boston"])
    doc = check_golden(out, "fed_beige_book")
    assert [(r["district"], r["edition"], r["release_date"]) for r in doc["rows"]] == [
        ("national_summary", "202610", "2026-10-14"),
        ("boston", "202610", "2026-10-14"),
    ]
    assert doc["rows"][1]["text"].startswith("Federal Reserve Bank of Boston")
    assert sum("beigebook202610-" in r.url.path for r in upstream.requests) == 13
    every = call("fed_beige_book", ctx, start="2026-10-01", include_text=False)
    assert len(every.rows) == 13 and every.rows[0].district == "national_summary"
    assert call("fed_beige_book", ctx, start="2026-10-01", as_of="2026-10-14T17:59:59Z").rows == []


# --- the Z.1 Financial Accounts ---------------------------------------------------------------------

Z1 = rf"{FED}/releases/z1"
Z1_UNIT = "Millions of dollars; amounts outstanding end of period, not seasonally adjusted"
Z1_FILES = {
    "csv/S1M_b.csv": (
        "date,FL152000005.Q,FL152090005.Q\n"
        "1945:Q4,837304,806720\n"
        "2025:Q3,201000000,180000000\n"
        "2025:Q4,203778920,182274207\n"
        "2026:Q1,204671712,183067096\n"
        "2026:Q2,217751104,ND\n"
    ),
    "data_dictionary/S1M_b.txt": (
        f"FL152000005.Q\tHouseholds and nonprofit organizations; total assets\tLine 1\t"
        f"S1M.b Households and nonprofit organizations\t{Z1_UNIT}\n"
        f"FL152090005.Q\tHouseholds and nonprofit organizations; net worth\tLine 42\t"
        f"S1M.b Households and nonprofit organizations\t{Z1_UNIT}\n"
    ),
    "csv/F51_1_s.csv": "date,LM893064105.Q\n2026:Q1,90000000\n2026:Q2,95000000\n",
    "data_dictionary/F51_1_s.txt": (
        f"LM893064105.Q\tAll sectors; corporate equities; asset\tLine 1\tF51.1.s Corporate equities\t{Z1_UNIT}\n"
    ),
    "csv/F3_2_s.csv": "date,FL313161105.Q,LM763061100.Q\n2026:Q1,30000000,1800000\n2026:Q2,31010000,ND\n",
    "data_dictionary/F3_2_s.txt": (
        f"FL313161105.Q\tFederal government; total marketable Treasury securities; liability\tLine 1\t"
        f"F3.2.s Treasury securities\t{Z1_UNIT}\n"
        f"LM763061100.Q\tU.S.-chartered depository institutions; Treasury securities; asset\tLine 12\t"
        f"F3.2.s Treasury securities\t{Z1_UNIT}\n"
    ),
    # a table marketlens-data's sources.yaml does not name: never read
    "csv/F4_1_s.csv": "date,FL103163003.Q\n2026:Q2,1\n",
}
Z1_MAPPING = (
    "new,old,title\nS1M.b,B.101,Households and nonprofit organizations\nF51.1.s,L.224,Corporate equities\n"
    "F3.2.s,L.210,Treasury securities\n"
)
Z1_MODIFIED = "Fri, 11 Sep 2026 16:00:14 GMT"


def _z1_row(quarter: str, folder: str) -> str:
    return (
        f'<div class="row"><div class="col-xs-2">{quarter}</div><div class="col-xs-5">'
        f'<a href="/releases/z1/{folder}/html/default.htm">HTML</a></div></div>'
    )


Z1_DATES = (
    "<html><body><!-- synthetic -->"
    + "".join(
        _z1_row(q, f)
        for q, f in (
            ("2026:Q2", "current"),
            ("2026:Q1", "20260611"),
            ("2025:Q4", "20260319"),
            ("2025:Q3", "20260109"),
        )
    )
    + "</body></html>"
)


def z1_routes(upstream):
    def csv_zip(_request):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, text in Z1_FILES.items():
                zf.writestr(name, text)
        return httpx.Response(200, content=buf.getvalue(), headers={"Last-Modified": Z1_MODIFIED})

    upstream.add(rf"{Z1}/release-dates\.htm", Z1_DATES)
    upstream.add(rf"{Z1}/current/z1_csv_files\.zip", csv_zip)
    upstream.add(rf"{Z1}/current/z1_table_mapping\.csv", Z1_MAPPING)


def test_fed_z1_golden(tmp_path, upstream, frozen_clock):
    z1_routes(upstream)
    out = call("fed_z1", context(tmp_path))
    doc = check_golden(out, "fed_z1")
    assert [(r["table"], r["series"], r["date"]) for r in doc["rows"]][:6] == [
        ("F3.2.s", "FL313161105.Q", "2026-03-31"),
        ("F3.2.s", "FL313161105.Q", "2026-06-30"),
        ("F3.2.s", "LM763061100.Q", "2026-03-31"),
        ("F51.1.s", "LM893064105.Q", "2026-03-31"),
        ("F51.1.s", "LM893064105.Q", "2026-06-30"),
        ("S1M.b", "FL152000005.Q", "2025-09-30"),
    ]
    by = {(r["series"], r["date"]): r for r in doc["rows"]}
    worth = by[("FL152090005.Q", "2026-03-31")]
    assert (worth["value"], worth["value_usd"], worth["line"], worth["old_table"]) == (
        183067096.0,
        183067096000000.0,
        42,
        "B.101",
    )
    # the quarter is knowable at 12:00 ET of the release that first carried it
    assert (worth["knowledge_time"], worth["release_date"], worth["stamp_estimated"]) == (
        "2026-06-11T16:00:00Z",
        "2026-09-11",
        False,
    )
    # the current release's quarter, at the ZIP's Last-Modified; ND is no row
    assert by[("FL152000005.Q", "2026-06-30")]["knowledge_time"] == "2026-09-11T16:00:14Z"
    assert ("FL152090005.Q", "2026-06-30") not in by
    assert {r["table"] for r in doc["rows"]} == {"S1M.b", "F51.1.s", "F3.2.s"}  # F4.1.s is not collected
    banks = by[("LM763061100.Q", "2026-03-31")]
    assert (banks["old_table"], banks["line"], banks["value_usd"]) == ("L.210", 12, 1800000000000.0)
    assert doc["provenance"]["authority"] == ["official"] and doc["notes"] == []


def test_fed_z1_filters_and_a_quarter_before_the_dates_page(tmp_path, upstream, frozen_clock):
    z1_routes(upstream)
    ctx = context(tmp_path)
    out = call("fed_z1", ctx, tables=["S1M_b"], series=["fl152090005"], start="1945-01-01")
    assert [(r.date.isoformat(), r.value) for r in out.rows] == [
        ("1945-12-31", 806720.0),
        ("2025-09-30", 180000000.0),
        ("2025-12-31", 182274207.0),
        ("2026-03-31", 183067096.0),
    ]
    first = out.rows[0]
    assert first.stamp_estimated and first.knowledge_time.isoformat() == "2026-01-09T17:00:00+00:00"


def test_fed_z1_as_of_before_the_release(tmp_path, upstream, frozen_clock):
    z1_routes(upstream)
    out = call("fed_z1", context(tmp_path), series=["FL152000005.Q"], as_of="2026-09-11T15:00:00Z")
    assert [r.date.isoformat() for r in out.rows] == ["2025-09-30", "2025-12-31", "2026-03-31"]


def test_fed_z1_names_a_table_it_does_not_collect(tmp_path, upstream, frozen_clock):
    z1_routes(upstream)
    out = call("fed_z1", context(tmp_path), tables=["F4.1.s"])
    assert out.rows == []
    assert out.notes == [
        "marketlens-data collects only the Z.1 tables its sources.yaml names (fedboard.z1_tables: S1M.b, "
        "F51.1.s, F3.2.s), so F4.1.s has no rows: add it there to collect it."
    ]
    with pytest.raises(ValueError, match="not a Z.1 series id"):
        call("fed_z1", context(tmp_path), series=["NOTASERIES"])
