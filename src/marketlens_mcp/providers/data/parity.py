"""Every marketlens-data dataset, mapped to the tools that read it or
excluded with a reason. tests/data/test_data_parity.py checks this list against
``omni.list_datasets()``, so a dataset added to marketlens-data must be
placed here before the suite passes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class Mapped:
    tools: tuple[str, ...]


@dataclass(frozen=True)
class Excluded:
    kind: Literal["covered", "second_wave", "not_planned", "internal"]
    reason: str


_COVERED = "read directly from Alpaca by the built-in Alpaca provider"
_LATER = "official source planned for a later release"
_INTERNAL = "a reference list omni uses to resolve symbols, not a research dataset"

#: Webull's stored datasets (owner, 2026-11-24): the owner's subscription covers their own use only.
_WEBULL = (
    "Webull's vendor data, read with one person's own subscription, which may not be served to anyone "
    "else; SEC stays the source of truth"
)
#: The World Gold Council's estimates (owner, 2026-12-08): gold.org's terms allow personal,
#: non-commercial use only and forbid distributing or displaying them without WGC's written consent.
_WGC = (
    "the World Gold Council's estimates of the world's gold by owner, typed in by one person under "
    "gold.org's terms, which allow personal, non-commercial use only: never served to anyone else"
)

PARITY: dict[str, Mapped | Excluded] = {
    # macro
    "fred.series": Mapped(("macro_series", "macro_series_catalog")),
    "bls.timeseries": Mapped(("macro_bls_series",)),
    "bea.nipa": Mapped(("macro_bea_table",)),
    "bls.cpi_schedule": Mapped(("macro_release_schedule",)),
    "bls.empsit_schedule": Mapped(("macro_release_schedule",)),
    "census.trade": Mapped(("macro_census_trade",)),
    "boj.series": Mapped(("macro_boj_series",)),
    "boe.series": Mapped(("macro_boe_series",)),
    "mof.jgb_yields": Mapped(("macro_jgb_yields",)),
    "regionalfed.surveys": Mapped(("macro_regional_fed_surveys",)),
    "finra.trace_aggregates": Mapped(("credit_trace_aggregates",)),
    "imf.gold_reserves": Mapped(("macro_gold_reserves",)),
    "imf.reserves": Mapped(("macro_total_reserves",)),
    "imf.gold_price": Mapped(("macro_gold_price",)),
    # SEC EDGAR
    "sec.submissions": Mapped(
        (
            "sec_filings",
            "filings_events",
            "sec_pay_vs_performance",
            "sec_segment_facts",
            "sec_foreign_quarterly",
            "company_ir_documents",
            "company_ir_targets",
        )
    ),
    "sec.company_facts": Mapped(("sec_xbrl_facts", "sec_fundamentals")),
    "sec.fundamentals": Mapped(("sec_fundamentals",)),
    "sec.earnings_releases": Mapped(("sec_earnings_releases", "sec_foreign_quarterly")),
    "sec.earnings_press_release_figures": Mapped(("sec_earnings_figures",)),
    "sec.filing_events": Mapped(("filings_events",)),
    "sec.xbrl_frames": Mapped(("sec_xbrl_frames",)),
    "sec.pay_vs_performance": Mapped(("sec_pay_vs_performance",)),
    "sec.earnings_guidance": Mapped(("sec_earnings_guidance",)),
    "sec.earnings_non_gaap": Mapped(("sec_earnings_non_gaap",)),
    "sec.earnings_release_figures": Mapped(("sec_earnings_release_figures",)),
    "sec.release_kpis": Mapped(("sec_release_kpis",)),
    "sec.segment_facts": Mapped(("sec_segment_facts",)),
    "sec.foreign_quarterly_statements": Mapped(("sec_foreign_quarterly",)),
    "company.ir_documents": Mapped(("company_ir_documents", "company_ir_targets")),
    "company.ir_targets": Mapped(("company_ir_targets",)),
    "sec.daily_index": Mapped(("sec_daily_index",)),
    "sec.form144": Mapped(("sec_form144",)),
    "sec.ipo_filings": Mapped(("sec_ipo_pipeline",)),
    "sec_insider.transactions": Mapped(("sec_insider_trades",)),
    "sec13f.holdings": Mapped(("sec_13f_holdings",)),
    "sec.fund_nport": Mapped(("sec_fund_nport",)),
    "sec.fund_expenses": Mapped(("sec_fund_expenses",)),
    "sec.fund_nport_holdings": Mapped(("sec_fund_holdings",)),
    # TWSE / MOPS
    "twse.monthly_revenue": Mapped(("twse_monthly_revenue",)),
    "twse.taiex": Mapped(("twse_taiex",)),
    # the Federal Reserve and the Treasury
    "fomc.meetings": Mapped(("fed_fomc_meetings",)),
    "fomc.statement": Mapped(("fed_fomc_statements",)),
    "fomc.projections": Mapped(("fed_fomc_projections",)),
    "fomc.minutes": Mapped(("fed_fomc_minutes",)),
    "fomc.beige_book": Mapped(("fed_beige_book",)),
    "nyfed.reference_rates": Mapped(("fed_reference_rates",)),
    "treasury.yield_curve": Mapped(("treasury_yield_curve",)),
    "fiscaldata.auctions": Mapped(("treasury_auctions",)),
    "fiscaldata.debt_to_penny": Mapped(("treasury_debt",)),
    "fiscaldata.tga_balance": Mapped(("treasury_tga",)),
    "fedboard.z1": Mapped(("fed_z1",)),
    # banks and money market funds
    "fdic.financials": Mapped(("bank_fdic_financials",)),
    "fdic.industry_summary": Mapped(("bank_fdic_industry",)),
    "sec.mmf_statistics": Mapped(("funds_mmf_statistics",)),
    # calendars
    "nasdaq.economic_events": Mapped(("calendar_economic",)),
    "nasdaq.earnings": Mapped(("calendar_earnings",)),
    "nasdaq.earnings_surprise": Mapped(("calendar_earnings_history",)),
    # holidays
    "nyse.holidays": Mapped(("calendar_us_holidays",)),
    "sifma.holidays": Mapped(("calendar_us_holidays",)),
    "opm.federal_holidays": Mapped(("calendar_us_holidays",)),
    # excluded
    "alpaca.stock_bars": Excluded("covered", _COVERED),
    "alpaca.stock_bars_intraday": Excluded("covered", _COVERED),
    "alpaca.stock_snapshot": Excluded("covered", _COVERED),
    "alpaca.crypto_snapshot": Excluded("covered", _COVERED),
    "alpaca.corporate_actions": Excluded("covered", _COVERED),
    "alpaca.corporate_events": Excluded("covered", _COVERED),
    "alpaca.news": Excluded("covered", _COVERED),
    "alpaca.option_bars": Excluded("covered", _COVERED),
    "alpaca.option_chain_snapshot": Excluded("covered", _COVERED),
    "eia.series": Excluded("second_wave", f"{_LATER} (needs EIA_API_KEY)"),
    "census.eits": Excluded("second_wave", f"{_LATER} (needs CENSUS_API_KEY)"),
    "dol.weekly_claims": Excluded("second_wave", f"{_LATER} (needs DOL_API_KEY)"),
    "census.indicator_calendar": Excluded("second_wave", _LATER),
    "bls.ppi_schedule": Excluded("second_wave", _LATER),
    "bls.eci_schedule": Excluded("second_wave", _LATER),
    "bls.jolts_schedule": Excluded("second_wave", _LATER),
    "bea.release_schedule": Excluded("second_wave", _LATER),
    "regionalfed.release_schedule": Excluded("second_wave", _LATER),
    "philfed.mbos_schedule": Excluded("second_wave", _LATER),
    "fedboard.release": Excluded("second_wave", _LATER),
    "fedboard.release_schedule": Excluded("second_wave", _LATER),
    "eia.wpsr_schedule": Excluded("second_wave", _LATER),
    "nyfed.rp_operations": Excluded("second_wave", _LATER),
    "nyfed.fx_swaps": Excluded("second_wave", _LATER),
    "nyfed.soma_summary": Excluded("second_wave", _LATER),
    "nyfed.staff_nowcast": Excluded("second_wave", _LATER),
    "nyfed.sce": Excluded("second_wave", _LATER),
    "nyfed.gscpi": Excluded("second_wave", _LATER),
    "nyfed.primary_dealer": Excluded("second_wave", _LATER),
    "clevelandfed.inflation_nowcast": Excluded("second_wave", _LATER),
    "philfed.spf": Excluded("second_wave", _LATER),
    "philfed.mbos": Excluded("second_wave", _LATER),
    "philfed.ads": Excluded("second_wave", _LATER),
    "cftc.cot": Excluded("second_wave", _LATER),
    "finra.short_interest": Excluded("second_wave", _LATER),
    "finra.regsho_daily": Excluded("second_wave", _LATER),
    "finra.margin_statistics": Excluded("second_wave", _LATER),
    "fiscaldata.dts_detail": Excluded("second_wave", _LATER),
    "fiscaldata.mts": Excluded("second_wave", _LATER),
    "treasury.auction_calendar": Excluded("second_wave", _LATER),
    "treasury.buyback_calendar": Excluded("second_wave", _LATER),
    "treasury.tic": Excluded("second_wave", _LATER),
    "treasury.tic_flows": Excluded("second_wave", _LATER),
    "ofr.financial_stress": Excluded("second_wave", _LATER),
    "atlantafed.rate_probs": Excluded("second_wave", _LATER),
    "bis.series": Excluded("second_wave", _LATER),
    "ecb.series": Excluded("second_wave", _LATER),
    "eurostat.series": Excluded("second_wave", _LATER),
    "imf.series": Excluded("second_wave", _LATER),
    "oecd.series": Excluded("second_wave", _LATER),
    "worldbank.indicator": Excluded("second_wave", _LATER),
    "sec_ownership.stakes": Excluded("second_wave", _LATER),
    "sec13f.covers": Excluded("second_wave", _LATER),
    "sec.advisers": Excluded("second_wave", _LATER),
    "sec.fund_advisers": Excluded("second_wave", _LATER),
    "sec13f.other_managers": Excluded("second_wave", _LATER),
    "sec.fails_to_deliver": Excluded("second_wave", _LATER),
    "nasdaq.earnings_forecast": Excluded(
        "second_wave",
        "Nasdaq.com's analyst EPS forecasts per fiscal year (vendor consensus), captured daily "
        "for the index funds' holdings; a tool reading it is planned",
    ),
    "cboe.put_call_ratio": Excluded(
        "not_planned",
        "the CSV archive ends in 2019; later sessions come only from scraping a fragile HTML page",
    ),
    "cme.fed_funds_futures": Excluded(
        "not_planned",
        "retired: Yahoo Finance quotes, not CME's settlements, which may not be fetched automatically",
    ),
    "cnn.fear_greed": Excluded("not_planned", "unofficial third-party endpoint"),
    "gdelt.news": Excluded("not_planned", "third-party news metadata; accrues only by polling"),
    "gdelt.tone": Excluded("not_planned", "third-party news metadata; accrues only by polling"),
    "reddit.posts": Excluded("not_planned", "third-party user text"),
    "kalshi.markets": Excluded("not_planned", "prediction-market odds; accrue only by polling"),
    "polymarket.markets": Excluded("not_planned", "prediction-market odds; accrue only by polling"),
    "alpaca.option_iv_daily": Excluded(
        "not_planned",
        "Alpaca's at-the-money implied volatility, accrued only by a daily collection; "
        "today's chain is read live by the built-in Alpaca provider",
    ),
    "webull.economic_calendar": Excluded("not_planned", _WEBULL),
    "webull.fundamentals": Excluded("not_planned", _WEBULL),
    "webull.institution_holding_changes": Excluded("not_planned", _WEBULL),
    "webull.institution_holdings": Excluded("not_planned", _WEBULL),
    "webull.institutions": Excluded("not_planned", _WEBULL),
    "webull.news": Excluded("not_planned", _WEBULL),
    "wgc.above_ground_stocks": Excluded("not_planned", _WGC),
    "sec.fund_tickers": Excluded("internal", _INTERNAL),
    "sec.ftd_cusips": Excluded("internal", _INTERNAL),
}
