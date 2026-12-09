"""stdout carries the MCP protocol over stdio: no data tool (nor
marketlens-data under it) may print. Every tool runs on fixtures here."""

from __future__ import annotations

import logging

from data_harness import SPECS, call, context
from test_banks import fdic_routes, mmf_routes
from test_calendars import earnings_routes, economic_routes, holiday_routes, surprise_routes
from test_fed_treasury import FISCAL, fomc_document_routes, fomc_routes, treasury_routes, z1_routes
from test_macro import (
    BEA,
    JGB,
    REGIONAL,
    TRACE,
    bls_routes,
    boe_routes,
    boj_routes,
    census_routes,
    fred_routes,
    imf_routes,
    jgb_routes,
    regional_routes,
    trace_routes,
)
from test_sec import sec_routes
from test_sec_research import IR_LIST, research_routes
from test_twse import twse_routes

ARGS = {
    "macro_series": {"series_ids": ["CPIAUCSL"]},
    "macro_bls_series": {"series_ids": ["LNS14000000"]},
    "macro_bea_table": {"table_name": "T10101"},
    "macro_census_trade": {"hs_codes": ["8542"], "flow": "exports"},
    "macro_boj_series": {"database": "FM01", "series_codes": ["STRDCLUCON"]},
    "macro_boe_series": {"series_codes": ["IUDBEDR"]},
    "macro_jgb_yields": JGB,
    "macro_regional_fed_surveys": REGIONAL,
    "credit_trace_aggregates": TRACE,
    "sec_filings": {"ticker": "TESTCO"},
    "sec_xbrl_facts": {"ticker": "TESTCO"},
    "sec_fundamentals": {"ticker": "TESTCO"},
    "sec_earnings_releases": {"ticker": "TESTCO"},
    "sec_earnings_figures": {"ticker": "TESTCO"},
    "filings_events": {"ticker": "EVNTCO"},
    "sec_xbrl_frames": {"tag": "Revenues", "period": "CY2026Q2"},
    "sec_pay_vs_performance": {"ticker": "PVPCO"},
    "sec_earnings_guidance": {"ticker": "GUIDCO"},
    "sec_earnings_non_gaap": {"ticker": "GUIDCO"},
    "sec_earnings_release_figures": {"ticker": "GUIDCO"},
    "sec_release_kpis": {"ticker": "GUIDCO"},
    "sec_segment_facts": {"ticker": "TESTCO"},
    "sec_foreign_quarterly": {"ticker": "FPICO"},
    "company_ir_documents": {"ticker": "TESTCO"},
    "company_ir_targets": {"ticker": "TESTCO"},
    "twse_monthly_revenue": {"tickers": ["TSM"], "start": "2026-09-01"},
    "sec_insider_trades": {"ticker": "TESTCO"},
    "sec_form144": {"ticker": "TESTCO"},
    "sec_ipo_pipeline": {},
    "sec_daily_index": {},
    "sec_13f_holdings": {"filer_cik": "9999950"},
    "sec_fund_nport": {"ticker": "TFUND"},
    "sec_fund_holdings": {"ticker": "TFUND"},
    "sec_fund_expenses": {"ticker": "TFUND"},
    "fed_fomc_projections": {"start": "2026-09-01"},
    "fed_fomc_minutes": {"start": "2026-09-01"},
    "fed_beige_book": {"start": "2026-10-01", "end": "2026-10-31"},
    "bank_fdic_financials": {"tickers": ["EXBK"]},
    "bank_fdic_industry": {"start_year": 2024},
    "funds_mmf_statistics": {"start": "2026-07-01"},
    "calendar_economic": {"start": "2026-10-01", "end": "2026-10-02"},
    "calendar_earnings": {"start": "2026-10-01", "end": "2026-10-02"},
    "calendar_earnings_history": {"tickers": ["TESTCO"]},
}


def test_no_tool_writes_to_stdout(tmp_path, upstream, keys, frozen_clock, capsys, monkeypatch):
    fred_routes(upstream)
    bls_routes(upstream)
    upstream.json_file(BEA, "bea.nipa__T10101.json")
    upstream.text_file(r"www\.bls\.gov/schedule/news_release/cpi\.htm", "bls.cpi_schedule.html")
    upstream.text_file(r"www\.bls\.gov/schedule/news_release/empsit\.htm", "bls.empsit_schedule.html")
    upstream.text_file(r"www\.bls\.gov/schedule/\d{4}/\d{2}_sched_list\.htm", "bls.schedule_month_list.html")
    research_routes(upstream)  # sec_routes and the research tools' filings
    from omni import config

    monkeypatch.setattr(config, "ir_documents_config", lambda: IR_LIST)
    fomc_routes(upstream)
    upstream.json_file(r"markets\.newyorkfed\.org/api/rates/all/search\.json", "nyfed.reference_rates.json")
    treasury_routes(upstream)
    z1_routes(upstream)
    upstream.json_file(rf"{FISCAL}/v1/accounting/od/auctions_query", "fiscaldata.auctions.json")
    upstream.json_file(rf"{FISCAL}/v2/accounting/od/debt_to_penny", "fiscaldata.debt_to_penny.json")
    upstream.json_file(rf"{FISCAL}/v1/accounting/dts/operating_cash_balance", "fiscaldata.tga_balance.json")
    economic_routes(upstream)
    earnings_routes(upstream)
    surprise_routes(upstream)
    holiday_routes(upstream)
    fomc_document_routes(upstream)  # a superset of fomc_routes' calendar
    fdic_routes(upstream, monkeypatch)  # SEC's ticker list with two banks' holders added
    mmf_routes(upstream)
    twse_routes(upstream)
    for routes in (
        census_routes,
        boj_routes,
        boe_routes,
        jgb_routes,
        regional_routes,
        trace_routes,
        imf_routes,
    ):
        routes(upstream)
    capsys.readouterr()
    answered = 0
    for name in SPECS:
        out = call(name, context(tmp_path), **ARGS.get(name, {}))
        answered += bool(out.rows)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert answered == 58


def test_the_placeholder_contact_warning_never_reaches_stdout(
    tmp_path, upstream, monkeypatch, capsys, caplog, recwarn
):
    # Without SEC_CONTACT_EMAIL marketlens-data warns (once per process) that it sends a
    # placeholder contact: to logging or stderr, never to stdout.
    from omni.sources import sec as omni_sec

    if hasattr(omni_sec, "_placeholder_warned"):
        monkeypatch.setattr(omni_sec, "_placeholder_warned", False)
    sec_routes(upstream)
    capsys.readouterr()
    with caplog.at_level(logging.WARNING):
        out = call("sec_filings", context(tmp_path), ticker="TESTCO")
    captured = capsys.readouterr()
    assert out.rows and captured.out == ""
    said = caplog.text + captured.err + " ".join(str(w.message) for w in recwarn)
    assert "SEC_CONTACT_EMAIL" in said
