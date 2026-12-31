"""Download indicators, target prices and exchange rates. Used by `just download-data`.

Every run fetches full history; loaders store only what is new or changed.
"""

import asyncio
import csv
import datetime
import logging
import pathlib
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from importlib import resources
from typing import Literal, Protocol

import httpx
import yfinance as yf  # type: ignore[import-untyped]
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from yfinance.exceptions import YFException  # type: ignore[import-untyped]

import coresat.core as csc
import coresat.db as csdb
import coresat.services.agent as csa

from .pipeline import IngestionPipeline, build_registry

log = logging.getLogger(__name__)

_TRIES = 3
_URLS = {
    "fred": "https://fred.stlouisfed.org/graph/fredgraph.csv?id={code}",
    "snb": "https://data.snb.ch/api/cube/{dataset}/data/csv/en",
    "cftc": "https://publicreporting.cftc.gov/resource/{dataset}.json"
    "?cftc_contract_market_code={key}&$order=report_date_as_yyyy_mm_dd&$limit=50000",
    "sf_fed": "https://www.frbsf.org/wp-content/uploads/news_sentiment_data.xlsx",
    "gepu": "https://www.policyuncertainty.com/media/Global_Policy_Uncertainty_Data.xlsx",
    "gpr": "https://www.matteoiacoviello.com/gpr_files/data_gpr_daily_recent.dta",
    "cape": "https://raw.githubusercontent.com/datasets/s-and-p-500/main/data/data.csv",
}
_YAHOO_ADAPTERS = {"indicator": "yahoo_series", "price": "yahoo_prices", "fx": "yahoo_fx"}


class CatalogItem(BaseModel):
    kind: Literal["indicator", "price", "fx"]
    group: str  # instrument type for prices
    name: str
    source: str
    code: str
    frequency: str
    revised: bool
    publish_lag_days: int
    currency: str


@dataclass(frozen=True)
class Coverage:
    code: str
    rows: int
    first_date: datetime.date
    last_date: datetime.date
    largest_gap_days: int | None
    largest_step_pct: float | None
    largest_step_date: datetime.date | None


class Fetcher(Protocol):
    async def fetch(self, item: CatalogItem) -> bytes: ...


def read_catalog() -> list[CatalogItem]:
    path = resources.files("coresat.services.ingestion").joinpath("market_catalog.csv")
    rows = csv.DictReader(path.read_text(encoding="utf-8").splitlines())
    return [CatalogItem.model_validate(row) for row in rows]


class WebFetcher:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client: httpx.AsyncClient = client

    async def fetch(self, item: CatalogItem) -> bytes:
        if item.source == "yahoo":
            return await asyncio.to_thread(self._yahoo, item.code)
        dataset, _, key = item.code.partition("/")
        url = _URLS[item.source].format(code=item.code, dataset=dataset, key=key)
        response = await self._client.get(url)
        response.raise_for_status()
        return response.content

    @staticmethod
    def _yahoo(ticker: str) -> bytes:
        # `end` is exclusive: the running trading day is left out until it is complete
        frame = yf.Ticker(ticker).history(
            start="1900-01-01",
            end=datetime.datetime.now(datetime.UTC).date().isoformat(),
            auto_adjust=False,
        )
        if frame.empty:
            raise ValueError(f"{ticker}: Yahoo returned no prices")
        payload: str = frame.to_csv()
        return payload.encode()


class MarketDownloader:
    def __init__(
        self,
        pipeline: IngestionPipeline,
        fetcher: Fetcher,
        raw_dir: pathlib.Path,
        pause_seconds: float,
    ) -> None:
        self._pipeline: IngestionPipeline = pipeline
        self._fetcher: Fetcher = fetcher
        self._raw_dir: pathlib.Path = raw_dir
        self._pause_seconds: float = pause_seconds

    async def run(self, items: Sequence[CatalogItem]) -> list[str]:
        """Load every item; returns kind and code of those that failed."""
        self._raw_dir.mkdir(parents=True, exist_ok=True)
        await self._register(items)
        failed: list[str] = []
        for index, item in enumerate(items, start=1):
            try:
                outcome = await self._load(item)
            except Exception as error:  # noqa: BLE001
                # Error boundary: one broken source must not stop the others.
                outcome = f"FAILED - {str(error).partition(chr(10))[0]}"
                failed.append(f"{item.kind} {item.code}")
            log.info("%d/%d %s %s: %s", index, len(items), item.source, item.code, outcome)
            await asyncio.sleep(self._pause_seconds)
        return failed

    async def _load(self, item: CatalogItem) -> str:
        payload = await self._fetch(item)
        filename = re.sub(r"[^\w.=^-]", "_", f"{item.kind}_{item.source}_{item.code}")
        (self._raw_dir / filename).write_bytes(payload)
        adapter = _YAHOO_ADAPTERS[item.kind] if item.source == "yahoo" else item.source
        report = await self._pipeline.run(adapter, payload, item.code)
        if report.status == "failed":
            raise ValueError(f"all {report.rows_in} rows are invalid")
        return f"{report.status} rows={report.rows_ok} set_aside={report.rows_quarantined}"

    async def _fetch(self, item: CatalogItem) -> bytes:
        for attempt in range(1, _TRIES):
            try:
                return await self._fetcher.fetch(item)
            except (OSError, ValueError, httpx.HTTPError, YFException) as error:
                log.warning("%s: try %d failed - %s", item.code, attempt, error)
                await asyncio.sleep(self._pause_seconds * 5 * attempt)
        return await self._fetcher.fetch(item)

    async def _register(self, items: Sequence[CatalogItem]) -> None:
        async with self._pipeline.engine.begin() as conn:
            for item in items:
                if item.kind == "indicator":
                    await conn.execute(
                        text(
                            "INSERT INTO series "
                            "(code, source, grp, name, frequency, revised, publish_lag_days) "
                            "VALUES (:code, :source, :group, :name, :frequency, :revised, "
                            ":publish_lag_days) ON CONFLICT (code) DO UPDATE SET "
                            "source = excluded.source, grp = excluded.grp, name = excluded.name, "
                            "frequency = excluded.frequency, revised = excluded.revised, "
                            "publish_lag_days = excluded.publish_lag_days"
                        ),
                        item.model_dump(),
                    )
                elif item.kind == "price":
                    await conn.execute(
                        text(
                            "INSERT INTO instruments (ticker, name, type, currency) "
                            "VALUES (:code, :name, :group, :currency) "
                            "ON CONFLICT (ticker) DO UPDATE SET currency = excluded.currency"
                        ),
                        item.model_dump(),
                    )


async def coverage(engine: AsyncEngine) -> list[Coverage]:
    """Range, largest hole and largest jump of every downloaded series."""
    codes = [item.code for item in read_catalog() if item.kind == "price"]
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "WITH points AS ("
                "(SELECT DISTINCT ON (s.code, o.date) s.code, o.date, o.value "
                "FROM observations o JOIN series s ON s.id = o.series_id "
                "ORDER BY s.code, o.date, o.fetched_at DESC) "
                "UNION ALL SELECT i.ticker, p.date, p.close::float FROM prices_daily p "
                "JOIN instruments i ON i.id = p.instrument_id WHERE i.ticker = ANY(:codes) "
                "UNION ALL SELECT base_ccy || quote_ccy || '=X (fx)', date, rate::float "
                "FROM fx_rates), "
                "steps AS (SELECT code, date, date - lag(date) OVER series AS gap, "
                "100 * abs(value / nullif(lag(value) OVER series, 0) - 1) AS step "
                "FROM points WINDOW series AS (PARTITION BY code ORDER BY date)) "
                "SELECT code, count(*) AS rows, min(date) AS first_date, max(date) AS last_date, "
                "max(gap) AS largest_gap_days, round(max(step)::numeric, 1)::float "
                "AS largest_step_pct, (array_agg(date ORDER BY step DESC NULLS LAST) "
                "FILTER (WHERE step IS NOT NULL))[1] AS largest_step_date FROM steps GROUP BY code ORDER BY code"
            ),
            {"codes": codes},
        )
        return [Coverage(**row) for row in rows.mappings()]


def _write_report(path: pathlib.Path, rows: Sequence[Coverage]) -> None:
    fields = list(Coverage.__dataclass_fields__)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(fields)
        writer.writerows([getattr(row, field) for field in fields] for row in rows)


async def download() -> list[str]:
    settings = csc.get_settings()
    await csdb.apply_schema(settings.admin_database_url)
    engine = csdb.create_engine(csdb.to_async_url(settings.admin_database_url))
    embedder = csa.OllamaEmbedder(settings.ollama_base_url, settings.ollama_embed_model)
    data_dir = pathlib.Path(settings.market_data_dir)
    try:
        async with httpx.AsyncClient(
            headers={"User-Agent": "market-data-download/1.0"}, timeout=60, follow_redirects=True
        ) as client:
            downloader = MarketDownloader(
                pipeline=IngestionPipeline(engine, build_registry(embedder)),
                fetcher=WebFetcher(client),
                raw_dir=data_dir / "raw",
                pause_seconds=1,
            )
            failed = await downloader.run(read_catalog())
        report = await coverage(engine)
        _write_report(data_dir / "coverage.csv", report)
        log.info(
            "%d series, %d values, %d failed: %s; report: %s",
            len(report),
            sum(row.rows for row in report),
            len(failed),
            ", ".join(failed) or "none",
            data_dir / "coverage.csv",
        )
        return failed
    finally:
        await engine.dispose()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    sys.exit(1 if asyncio.run(download()) else 0)


if __name__ == "__main__":
    main()
