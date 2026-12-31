"""Market-data adapters: each source's quirks become clean dated values."""

import datetime
import io
import json
import zipfile

import pandas as pd  # type: ignore[import-untyped]
import pytest

import coresat.services.ingestion as csi

DAY = datetime.date


def _xlsx(sheet: str, rows: list[list[str | float]]) -> bytes:
    cells = "".join(
        f'<row r="{r}">'
        + "".join(
            f'<c r="{"ABCD"[c]}{r}" t="inlineStr"><is><t>{value}</t></is></c>'
            if isinstance(value, str)
            else f'<c r="{"ABCD"[c]}{r}"><v>{value}</v></c>'
            for c, value in enumerate(row)
        )
        + "</row>"
        for r, row in enumerate(rows, start=1)
    )
    namespace = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            f"xl/worksheets/{sheet}.xml",
            f'<worksheet xmlns="{namespace}"><sheetData>{cells}</sheetData></worksheet>',
        )
    return buffer.getvalue()


def test_fred_skips_holidays_and_quarantines_garbage() -> None:
    payload = b"observation_date,DGS10\n2026-12-24,4.1\n2026-12-25,\n2026-12-28,.\n2026-12-29,x\n"
    valid, rejects = csi.FredCsvAdapter().parse(payload, "DGS10")
    assert [(v.code, v.date, v.value) for v in valid] == [("DGS10", DAY(2026, 12, 24), 4.1)]
    assert [r.row["date"] for r in rejects] == ["2026-12-29"]


def test_fred_error_page_is_not_mistaken_for_an_empty_series() -> None:
    with pytest.raises(ValueError, match="DGS10"):
        csi.FredCsvAdapter().parse(b"<html>Service unavailable</html>", "DGS10")


def test_yahoo_indicator_uses_unadjusted_close_and_exchange_date() -> None:
    payload = (
        b"Date,Open,High,Low,Close,Adj Close,Volume\n"
        b"2026-12-29 00:00:00-05:00,1,3,1,2.5,2.4,10\n"
        b"2026-12-30 00:00:00-05:00,1,3,1,,,0\n"
    )
    valid, rejects = csi.YahooSeriesAdapter().parse(payload, "^VXN")
    assert [(v.code, v.date, v.value) for v in valid] == [("^VXN", DAY(2026, 12, 29), 2.5)]
    assert rejects == []


def test_yahoo_fx_splits_pair_and_quarantines_impossible_rate() -> None:
    payload = b"Date,Close\n2026-12-29 00:00:00+00:00,0.79\n2026-12-30 00:00:00+00:00,0.0\n"
    valid, rejects = csi.YahooFxAdapter().parse(payload, "USDCHF=X")
    assert [(v.base_ccy, v.quote_ccy, v.rate) for v in valid] == [("USD", "CHF", 0.79)]
    assert len(rejects) == 1


def test_snb_picks_one_dimension_and_ignores_blanks() -> None:
    payload = (
        '\ufeff"CubeId";"snbgwdzid"\r\n"PublishingDate";"2026-12-28 10:00"\r\n\r\n'
        '"Date";"D0";"Value"\r\n"2019-06-12";"LZ";\r\n"2019-06-13";"LZ";"-0.75"\r\n'
        '"2019-06-13";"SARON";"-0.7"\r\n'
    ).encode()
    valid, _ = csi.SnbCsvAdapter().parse(payload, "snbgwdzid/LZ")
    assert [(v.date, v.value) for v in valid] == [(DAY(2019, 6, 13), -0.75)]


@pytest.mark.parametrize("prefix", ["lev_money_positions", "m_money_positions"])
def test_cftc_nets_long_minus_short_for_both_report_types(prefix: str) -> None:
    suffix = "_all" if prefix.startswith("m_") else ""
    row = {
        "report_date_as_yyyy_mm_dd": "2026-12-28T00:00:00.000",
        f"{prefix}_long{suffix}": "100",
        f"{prefix}_short{suffix}": "130",
    }
    valid, _ = csi.CftcJsonAdapter().parse(json.dumps([row]).encode(), "gpe5-46if/209742")
    assert [(v.date, v.value) for v in valid] == [(DAY(2026, 12, 28), -30)]


def test_news_sentiment_reads_excel_day_numbers() -> None:
    payload = _xlsx("sheet2", [["date", "News Sentiment"], [29221, -0.04]])
    valid, _ = csi.NewsSentimentXlsxAdapter().parse(payload, "NEWS_SENTIMENT")
    assert [(v.date, v.value) for v in valid] == [(DAY(1980, 1, 1), -0.04)]


def test_world_uncertainty_joins_year_and_month_and_skips_footer() -> None:
    payload = _xlsx(
        "sheet1",
        [["Year", "Month", "GEPU_current", "GEPU_ppp"], [1997, 2, 77.8, 78.8], ["Source: x"]],
    )
    valid, _ = csi.GepuXlsxAdapter().parse(payload, "GEPU_current")
    assert [(v.date, v.value) for v in valid] == [(DAY(1997, 2, 1), 77.8)]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_spreadsheet_with_entity_definitions_is_refused(encoding: str) -> None:
    xml = '<!DOCTYPE x [<!ENTITY a "1997">]><worksheet><c r="A1"><v>&a;</v></c></worksheet>'
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("xl/worksheets/sheet1.xml", xml.encode(encoding))
    with pytest.raises(ValueError, match=r"DTD|decode"):
        csi.GepuXlsxAdapter().parse(buffer.getvalue(), "GEPU_current")


def test_war_risk_reads_stata_file() -> None:
    buffer = io.BytesIO()
    frame = pd.DataFrame(
        {"date": pd.to_datetime(["2026-12-27", "2026-12-28"]), "GPRD": [133.5, None]}
    )
    frame.to_stata(buffer, write_index=False)
    valid, _ = csi.GprStataAdapter().parse(buffer.getvalue(), "GPRD")
    assert [(v.date, v.value) for v in valid] == [(DAY(2026, 12, 27), 133.5)]


def test_cape_skips_months_without_ratio() -> None:
    payload = b"Date,SP500,PE10\n1880-12-01,5.8,\n1881-01-01,6.19,18.47\n"
    valid, _ = csi.CapeCsvAdapter().parse(payload, "PE10")
    assert [(v.date, v.value) for v in valid] == [(DAY(1881, 1, 1), 18.47)]
