"""Adapters for downloaded market data: one class per source layout."""

import csv
import datetime
import io
import json
import re
import zipfile
from collections.abc import Iterable, Iterator
from typing import cast
from xml.etree import ElementTree

import pandas as pd  # type: ignore[import-untyped]  # installed with yfinance
from pydantic import BaseModel, ValidationError

import coresat.domain as csd

from .adapters import DailyPricesCsvAdapter, ParseResult, _reason

_SHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_EXCEL_DAY_ZERO = datetime.date(1899, 12, 30)


def _code(source_ref: str | None) -> str:
    if not source_ref:
        raise ValueError("market data requires source_ref = series code")
    return source_ref


def _collect(
    code: str,
    model: type[BaseModel],
    fixed: dict[str, str],
    value_field: str,
    pairs: Iterable[tuple[str, str | None]],
) -> ParseResult:
    """Validate (date, value) pairs; blanks are holidays, not errors."""
    valid: list[BaseModel] = []
    rejects: list[csd.RejectedRow] = []
    for date, value in pairs:
        if value is None or value.strip().lower() in ("", ".", "nan"):
            continue
        try:
            valid.append(model.model_validate({**fixed, "date": date, value_field: value}))
        except ValidationError as error:
            row: dict[str, str | None] = {"date": date, "value": value}
            rejects.append(csd.RejectedRow(row=row, reason=_reason(error)))
    if not valid and not rejects:
        raise ValueError(f"{code}: no values in download")
    return valid, rejects


def _observations(code: str, pairs: Iterable[tuple[str, str | None]]) -> ParseResult:
    return _collect(code, csd.ObservationRecord, {"code": code}, "value", pairs)


def _columns(payload: bytes, date: str, value: str) -> Iterator[tuple[str, str | None]]:
    reader = csv.DictReader(io.StringIO(payload.decode("utf-8-sig")))
    if not {date, value} <= set(reader.fieldnames or []):
        raise ValueError(f"{value}: unexpected file layout")
    for row in reader:
        yield row[date], row[value]


def _yahoo_closes(payload: bytes) -> Iterator[tuple[str, str | None]]:
    # timestamps carry the exchange's offset; the leading date is the trading day
    return ((date[:10], close) for date, close in _columns(payload, "Date", "Close"))


def _sheet_rows(payload: bytes, sheet: str) -> Iterator[dict[str, str]]:
    """Rows of numeric cells as {column letter: value}; text cells are left out."""
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        # decoded here, so a declared encoding cannot hide a DTD from the check
        xml = archive.read(f"xl/worksheets/{sheet}.xml").decode("utf-8-sig")
    if "<!DOCTYPE" in xml:  # entity expansion attack; real spreadsheets never have one
        raise ValueError(f"{sheet}: DTD not allowed")
    root = ElementTree.fromstring(xml)
    for row in root.iter(f"{_SHEET_NS}row"):
        cells: dict[str, str] = {}
        for cell in row.iter(f"{_SHEET_NS}c"):
            value = cell.findtext(f"{_SHEET_NS}v")
            if value is not None and cell.get("t", "n") == "n":
                cells[re.sub(r"\d", "", cell.get("r", ""))] = value
        yield cells


class FredCsvAdapter:
    name = "fred"
    version = "1"

    def parse(self, payload: bytes, source_ref: str | None, /) -> ParseResult:
        code = _code(source_ref)
        return _observations(code, _columns(payload, "observation_date", code))


class YahooSeriesAdapter:
    name = "yahoo_series"
    version = "1"

    def parse(self, payload: bytes, source_ref: str | None, /) -> ParseResult:
        return _observations(_code(source_ref), _yahoo_closes(payload))


class YahooPricesAdapter(DailyPricesCsvAdapter):
    """Own name, so a later `just ingest-all` still skips its unchanged seed files."""

    name = "yahoo_prices"


class YahooFxAdapter:
    """Ticker USDCHF=X holds CHF per 1 USD."""

    name = "yahoo_fx"
    version = "1"

    def parse(self, payload: bytes, source_ref: str | None, /) -> ParseResult:
        code = _code(source_ref)
        pair = {"base_ccy": code[:3], "quote_ccy": code[3:6]}
        return _collect(code, csd.FxRateRecord, pair, "rate", _yahoo_closes(payload))


class SnbCsvAdapter:
    """SNB cube export; source_ref is cube/dimension, e.g. snbgwdzid/LZ."""

    name = "snb"
    version = "1"

    def parse(self, payload: bytes, source_ref: str | None, /) -> ParseResult:
        code = _code(source_ref)
        dimension = code.split("/")[1]
        rows = csv.reader(io.StringIO(payload.decode("utf-8-sig")), delimiter=";")
        pairs = ((row[0], row[2]) for row in rows if len(row) == 3 and row[1] == dimension)
        return _observations(code, pairs)


class CftcJsonAdapter:
    """Net contracts (long minus short) of leveraged funds, or managed money for gold."""

    name = "cftc"
    version = "1"

    def parse(self, payload: bytes, source_ref: str | None, /) -> ParseResult:
        rows: list[dict[str, str]] = json.loads(payload)
        return _observations(
            _code(source_ref),
            ((row["report_date_as_yyyy_mm_dd"][:10], self._net(row)) for row in rows),
        )

    @staticmethod
    def _net(row: dict[str, str]) -> str:
        if "m_money_positions_long_all" in row:
            long, short = row["m_money_positions_long_all"], row["m_money_positions_short_all"]
        else:
            long, short = row["lev_money_positions_long"], row["lev_money_positions_short"]
        return str(int(long) - int(short))


class NewsSentimentXlsxAdapter:
    name = "sf_fed"
    version = "1"

    def parse(self, payload: bytes, source_ref: str | None, /) -> ParseResult:
        pairs = (
            (str(_EXCEL_DAY_ZERO + datetime.timedelta(days=int(row["A"]))), row.get("B"))
            for row in _sheet_rows(payload, "sheet2")
            if "A" in row
        )
        return _observations(_code(source_ref), pairs)


class GepuXlsxAdapter:
    name = "gepu"
    version = "1"

    def parse(self, payload: bytes, source_ref: str | None, /) -> ParseResult:
        rows = (row for row in _sheet_rows(payload, "sheet1") if {"A", "B"} <= row.keys())
        pairs = ((f"{row['A']}-{int(row['B']):02d}-01", row.get("C")) for row in rows)
        return _observations(_code(source_ref), pairs)


class GprStataAdapter:
    name = "gpr"
    version = "1"

    def parse(self, payload: bytes, source_ref: str | None, /) -> ParseResult:
        code = _code(source_ref)
        frame = cast(pd.DataFrame, pd.read_stata(io.BytesIO(payload), columns=["date", code]))
        pairs = (
            (str(date.date()), str(value))
            for date, value in zip(frame["date"], frame[code], strict=True)
        )
        return _observations(code, pairs)


class CapeCsvAdapter:
    name = "cape"
    version = "1"

    def parse(self, payload: bytes, source_ref: str | None, /) -> ParseResult:
        code = _code(source_ref)
        return _observations(code, _columns(payload, "Date", code))
