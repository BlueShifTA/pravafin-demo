"""Market-data download (integration): history, revisions, failure isolation.

Auto-skips when Postgres is down (`just stack-up` to run).
"""

import datetime
import pathlib
from collections.abc import AsyncIterator

import asyncpg
import httpx
import pandas as pd  # type: ignore[import-untyped]
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

import coresat.db as csdb
import coresat.services.ingestion as csi

ADMIN_DSN = "postgresql://postgres:postgres@localhost:5434/coresat_test"

JOBLESS = csi.CatalogItem(
    kind="indicator",
    group="Jobs",
    name="Test jobless",
    source="fred",
    code="TSTRATE",
    frequency="monthly",
    revised=True,
    publish_lag_days=40,
    currency="",
)
FUND = csi.CatalogItem(
    kind="price",
    group="etf",
    name="Test fund",
    source="yahoo",
    code="TSTF.MI",
    frequency="daily",
    revised=False,
    publish_lag_days=1,
    currency="EUR",
)
RATE = csi.CatalogItem(
    kind="fx",
    group="Exchange rate",
    name="TTT per USD",
    source="yahoo",
    code="USDTTT=X",
    frequency="daily",
    revised=False,
    publish_lag_days=1,
    currency="TTT",
)

PAYLOADS = {
    "TSTRATE": b"observation_date,TSTRATE\n2020-01-01,3.5\n2020-02-01,3.6\n",
    "TSTF.MI": b"Date,Open,High,Low,Close,Volume\n2026-01-05 00:00:00+01:00,1,2,1,1.5,10\n",
    "USDTTT=X": b"Date,Close\n2026-01-05 00:00:00+00:00,0.8\n",
}


class _FakeFetcher:
    def __init__(self, payloads: dict[str, bytes]) -> None:
        self._payloads: dict[str, bytes] = payloads

    async def fetch(self, item: csi.CatalogItem) -> bytes:
        if item.code not in self._payloads:
            raise OSError("source is down")
        return self._payloads[item.code]


class _NoEmbedder:
    async def embed(self, query: str) -> list[float]:
        raise NotImplementedError(query)


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    try:
        admin = await asyncpg.connect(ADMIN_DSN, timeout=3)
    except OSError, asyncpg.PostgresError, TimeoutError:
        pytest.skip("postgres not running — just stack-up")
    await csdb.apply_schema(ADMIN_DSN)
    await admin.execute("TRUNCATE ingest_quarantine, ingest_runs RESTART IDENTITY CASCADE")
    await admin.execute("DELETE FROM series WHERE code = 'TSTRATE'")
    await admin.execute("DELETE FROM instruments WHERE ticker = 'TSTF.MI'")
    await admin.execute("DELETE FROM fx_rates WHERE quote_ccy = 'TTT'")
    await admin.close()
    engine = csdb.create_engine(csdb.to_async_url(ADMIN_DSN))
    yield engine
    await engine.dispose()


async def _download(
    engine: AsyncEngine, raw_dir: pathlib.Path, payloads: dict[str, bytes]
) -> list[str]:
    downloader = csi.MarketDownloader(
        pipeline=csi.IngestionPipeline(engine, csi.build_registry(_NoEmbedder())),
        fetcher=_FakeFetcher(payloads),
        raw_dir=raw_dir,
        pause_seconds=0,
    )
    return await downloader.run([JOBLESS, FUND, RATE])


async def _rows(engine: AsyncEngine, sql: str) -> list[tuple[object, ...]]:
    async with engine.connect() as conn:
        return [tuple(row) for row in await conn.execute(text(sql))]


OBSERVATIONS = (
    "SELECT o.date, o.value, o.published_on, o.publish_estimated FROM observations o "
    "JOIN series s ON s.id = o.series_id WHERE s.code = 'TSTRATE' ORDER BY o.date, o.fetched_at"
)


async def test_first_run_fills_every_table_and_keeps_raw_files(
    engine: AsyncEngine, tmp_path: pathlib.Path
) -> None:
    assert await _download(engine, tmp_path, PAYLOADS) == []
    observations = await _rows(engine, OBSERVATIONS)
    assert observations == [
        (datetime.date(2020, 1, 1), 3.5, datetime.date(2020, 2, 10), True),
        (datetime.date(2020, 2, 1), 3.6, datetime.date(2020, 3, 12), True),
    ]
    prices = await _rows(
        engine,
        "SELECT i.currency, p.close FROM prices_daily p "
        "JOIN instruments i ON i.id = p.instrument_id WHERE i.ticker = 'TSTF.MI'",
    )
    assert [(currency, float(str(close))) for currency, close in prices] == [("EUR", 1.5)]
    assert await _rows(
        engine, "SELECT base_ccy, rate::float FROM fx_rates WHERE quote_ccy = 'TTT'"
    ) == [("USD", 0.8)]
    assert (tmp_path / "indicator_fred_TSTRATE").read_bytes() == PAYLOADS["TSTRATE"]


async def test_rerun_keeps_old_version_of_revised_value_and_adds_no_duplicates(
    engine: AsyncEngine, tmp_path: pathlib.Path
) -> None:
    await _download(engine, tmp_path, PAYLOADS)
    revised = b"observation_date,TSTRATE\n2020-01-01,3.5\n2020-02-01,3.9\n"
    await _download(engine, tmp_path, PAYLOADS | {"TSTRATE": revised})
    await _download(engine, tmp_path, PAYLOADS | {"TSTRATE": revised})
    rows = await _rows(engine, OBSERVATIONS)
    assert [row[1] for row in rows] == [3.5, 3.6, 3.9]
    # the revision became known on download day, never earlier
    assert rows[2][2] == datetime.datetime.now(datetime.UTC).date()
    assert rows[2][3] is False


async def test_late_value_counts_as_published_no_earlier_than_the_download_that_missed_it(
    engine: AsyncEngine, tmp_path: pathlib.Path
) -> None:
    await _download(engine, tmp_path, PAYLOADS)
    late = PAYLOADS["TSTRATE"] + b"2020-03-01,3.7\n"
    await _download(engine, tmp_path, PAYLOADS | {"TSTRATE": late})
    rows = await _rows(engine, OBSERVATIONS)
    # date + 40 days would be April 2020, but the first run already proved it was missing
    assert rows[2][:3] == (
        datetime.date(2020, 3, 1),
        3.7,
        datetime.datetime.now(datetime.UTC).date(),
    )


async def test_fresh_value_is_never_published_after_its_download(
    engine: AsyncEngine, tmp_path: pathlib.Path
) -> None:
    today = datetime.datetime.now(datetime.UTC).date()
    fresh = f"observation_date,TSTRATE\n{today},3.5\n".encode()
    await _download(engine, tmp_path, PAYLOADS | {"TSTRATE": fresh})
    assert [row[2] for row in await _rows(engine, OBSERVATIONS)] == [today]


async def test_going_back_to_an_earlier_file_restores_the_value(
    engine: AsyncEngine, tmp_path: pathlib.Path
) -> None:
    glitch = b"observation_date,TSTRATE\n2020-01-01,3.5\n2020-02-01,99\n"
    for payload in (PAYLOADS["TSTRATE"], glitch, PAYLOADS["TSTRATE"]):
        await _download(engine, tmp_path, PAYLOADS | {"TSTRATE": payload})
    assert [row[1] for row in await _rows(engine, OBSERVATIONS)] == [3.5, 3.6, 99, 3.6]


async def test_corrected_price_replaces_the_stored_one(
    engine: AsyncEngine, tmp_path: pathlib.Path
) -> None:
    await _download(engine, tmp_path, PAYLOADS)
    corrected = PAYLOADS["TSTF.MI"].replace(b"1,2,1,1.5", b"1,2,1,1.8")
    await _download(engine, tmp_path, PAYLOADS | {"TSTF.MI": corrected})
    closes = await _rows(
        engine,
        "SELECT p.close::float FROM prices_daily p "
        "JOIN instruments i ON i.id = p.instrument_id WHERE i.ticker = 'TSTF.MI'",
    )
    assert closes == [(1.8,)]


async def test_reseeding_old_csv_does_not_overwrite_downloaded_prices(
    engine: AsyncEngine, tmp_path: pathlib.Path
) -> None:
    pipeline = csi.IngestionPipeline(engine, csi.build_registry(_NoEmbedder()))
    seed = PAYLOADS["TSTF.MI"].replace(b"1,2,1,1.5", b"1,2,1,1.1")
    await pipeline.run("daily_prices_csv", seed, "TSTF.MI")
    await _download(engine, tmp_path, PAYLOADS)
    assert (await pipeline.run("daily_prices_csv", seed, "TSTF.MI")).status == "skipped"


async def test_failed_or_empty_source_is_reported_and_others_still_load(
    engine: AsyncEngine, tmp_path: pathlib.Path
) -> None:
    payloads = {"USDTTT=X": PAYLOADS["USDTTT=X"], "TSTRATE": b"observation_date,TSTRATE\n"}
    for _ in range(2):  # an empty file must fail again, not count as already loaded
        assert await _download(engine, tmp_path, payloads) == [
            "indicator TSTRATE",
            "price TSTF.MI",
        ]
    assert len(await _rows(engine, "SELECT 1 FROM fx_rates WHERE quote_ccy = 'TTT'")) == 1


async def test_report_shows_range_and_largest_gap(
    engine: AsyncEngine, tmp_path: pathlib.Path
) -> None:
    gap = b"observation_date,TSTRATE\n2020-01-01,3.5\n2020-06-01,7\n"
    await _download(engine, tmp_path, PAYLOADS | {"TSTRATE": gap})
    report = {row.code: row for row in await csi.coverage(engine)}
    row = report["TSTRATE"]
    assert (row.rows, row.first_date, row.last_date, row.largest_gap_days) == (
        2,
        datetime.date(2020, 1, 1),
        datetime.date(2020, 6, 1),
        152,
    )
    assert (row.largest_step_pct, row.largest_step_date) == (100, datetime.date(2020, 6, 1))
    assert report["USDTTT=X (fx)"].rows == 1


async def test_web_fetcher_splits_dataset_and_key_and_rejects_http_errors() -> None:
    requested: list[httpx.URL] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requested.append(request.url)
        return httpx.Response(200 if len(requested) == 1 else 503, content=b"[]")

    item = JOBLESS.model_copy(update={"source": "cftc", "code": "gpe5-46if/209742"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        fetcher = csi.WebFetcher(client)
        assert await fetcher.fetch(item) == b"[]"
        with pytest.raises(httpx.HTTPStatusError):
            await fetcher.fetch(item)
    assert requested[0].path == "/resource/gpe5-46if.json"
    assert requested[0].params["cftc_contract_market_code"] == "209742"


async def test_yahoo_leaves_out_the_running_day_and_rejects_empty_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    today = datetime.datetime.now(datetime.UTC).date()
    days = pd.DatetimeIndex([today - datetime.timedelta(days=1), today], name="Date")
    prices = pd.DataFrame({"Close": [1.5, 1.6]}, index=days)

    class _Ticker:
        def __init__(self, ticker: str) -> None:
            self._prices: pd.DataFrame = prices if ticker == "TSTF.MI" else prices.head(0)

        def history(self, start: str, end: str, auto_adjust: bool) -> pd.DataFrame:
            assert not auto_adjust
            return self._prices[(self._prices.index >= start) & (self._prices.index < end)]

    monkeypatch.setattr("yfinance.Ticker", _Ticker)
    async with httpx.AsyncClient() as client:
        fetcher = csi.WebFetcher(client)
        payload = await fetcher.fetch(FUND)
        assert payload.decode().splitlines()[1:] == [f"{days[0].date()},1.5"]
        with pytest.raises(ValueError, match="no prices"):
            await fetcher.fetch(FUND.model_copy(update={"code": "GONE"}))


async def test_source_that_recovers_on_retry_is_not_reported_as_failed(
    engine: AsyncEngine, tmp_path: pathlib.Path
) -> None:
    class _FlakyFetcher(_FakeFetcher):
        calls = 0

        async def fetch(self, item: csi.CatalogItem) -> bytes:
            self.calls += 1
            if self.calls < 3:
                raise OSError("try again")
            return await super().fetch(item)

    downloader = csi.MarketDownloader(
        pipeline=csi.IngestionPipeline(engine, csi.build_registry(_NoEmbedder())),
        fetcher=_FlakyFetcher(PAYLOADS),
        raw_dir=tmp_path,
        pause_seconds=0,
    )
    assert await downloader.run([JOBLESS]) == []


def test_shipped_catalog_lists_the_approved_series() -> None:
    items = csi.read_catalog()
    counts = {
        kind: sum(item.kind == kind for item in items) for kind in ("indicator", "price", "fx")
    }
    assert counts == {"indicator": 138, "price": 7, "fx": 4}
    assert len({(item.kind, item.code) for item in items}) == len(items)
