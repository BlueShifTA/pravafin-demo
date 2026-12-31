"""Pipeline: checksum → run row → parse → load valid / quarantine rejects → finalize."""

import hashlib
import json
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

import coresat.domain as csd
import coresat.services.agent as csa
from coresat.services.ingestion.adapters import (
    DailyPricesCsvAdapter,
    FinancialsYearlyCsvAdapter,
    FundamentalsCsvAdapter,
    FundsCsvAdapter,
    ISharesHoldingsCsvAdapter,
    PdfAdapter,
    SourceAdapter,
    UniverseCsvAdapter,
)
from coresat.services.ingestion.loaders import (
    DocChunkLoader,
    Loader,
    load_financials_yearly,
    load_fundamentals,
    load_funds,
    load_fx_rates,
    load_holdings,
    load_instruments,
    load_observations,
    load_prices,
)
from coresat.services.ingestion.market_adapters import (
    CapeCsvAdapter,
    CftcJsonAdapter,
    FredCsvAdapter,
    GepuXlsxAdapter,
    GprStataAdapter,
    NewsSentimentXlsxAdapter,
    SnbCsvAdapter,
    YahooFxAdapter,
    YahooPricesAdapter,
    YahooSeriesAdapter,
)


@dataclass(frozen=True)
class AdapterEntry:
    adapter: SourceAdapter
    loader: Loader


def build_registry(embedder: csa.Embedder) -> dict[str, AdapterEntry]:
    entries = (
        AdapterEntry(UniverseCsvAdapter(), load_instruments),
        AdapterEntry(DailyPricesCsvAdapter(), load_prices),
        AdapterEntry(ISharesHoldingsCsvAdapter(), load_holdings),
        AdapterEntry(FundamentalsCsvAdapter(), load_fundamentals),
        AdapterEntry(FinancialsYearlyCsvAdapter(), load_financials_yearly),
        AdapterEntry(FundsCsvAdapter(), load_funds),
        AdapterEntry(PdfAdapter(), DocChunkLoader(embedder)),
        AdapterEntry(FredCsvAdapter(), load_observations),
        AdapterEntry(YahooSeriesAdapter(), load_observations),
        AdapterEntry(SnbCsvAdapter(), load_observations),
        AdapterEntry(CftcJsonAdapter(), load_observations),
        AdapterEntry(NewsSentimentXlsxAdapter(), load_observations),
        AdapterEntry(GepuXlsxAdapter(), load_observations),
        AdapterEntry(GprStataAdapter(), load_observations),
        AdapterEntry(CapeCsvAdapter(), load_observations),
        AdapterEntry(YahooFxAdapter(), load_fx_rates),
        AdapterEntry(YahooPricesAdapter(), load_prices),
    )
    return {entry.adapter.name: entry for entry in entries}


class IngestionPipeline:
    def __init__(self, engine: AsyncEngine, registry: dict[str, AdapterEntry]) -> None:
        self.engine = engine
        self._registry = registry

    async def run(
        self, adapter_name: str, payload: bytes, source_ref: str | None = None
    ) -> csd.IngestReport:
        """Ingest one payload. Same payload twice → 'skipped' (checksum idempotency)."""
        entry = self._registry[adapter_name]
        version = entry.adapter.version
        checksum = hashlib.sha256(
            f"{adapter_name}:{version}".encode() + b"\0" + payload
        ).hexdigest()

        async with self.engine.begin() as conn:
            done = (
                await conn.execute(
                    text(
                        # a newer file for the same source_ref means this payload is a
                        # return to earlier values and must load again
                        "SELECT id FROM ingest_runs run "
                        "WHERE checksum = :checksum AND status = 'succeeded' "
                        "AND NOT EXISTS (SELECT 1 FROM ingest_runs newer "
                        "WHERE newer.source = run.source AND newer.source_ref = run.source_ref "
                        "AND newer.started_at > run.started_at)"
                    ),
                    {"checksum": checksum},
                )
            ).first()
            if done is not None:
                return csd.IngestReport(
                    run_id=done.id,
                    source=adapter_name,
                    status="skipped",
                    rows_in=0,
                    rows_ok=0,
                    rows_quarantined=0,
                )
            # The run row commits before parse/load, so a crash mid-load leaves a
            # non-succeeded row with this checksum. On resume the succeeded-skip
            # above won't match it, so reuse (reset) that row instead of
            # re-inserting — a bare INSERT would trip the checksum UNIQUE key.
            run_id = (
                await conn.execute(
                    text(
                        "INSERT INTO ingest_runs (source, adapter_version, checksum, source_ref) "
                        "VALUES (:source, :version, :checksum, :source_ref) "
                        "ON CONFLICT (checksum) DO UPDATE SET "
                        "status = 'running', started_at = now(), finished_at = NULL "
                        "RETURNING id"
                    ),
                    {
                        "source": adapter_name,
                        "version": version,
                        "checksum": checksum,
                        "source_ref": source_ref,
                    },
                )
            ).scalar_one()

        valid, rejects = entry.adapter.parse(payload, source_ref)
        status = "succeeded" if valid or not rejects else "failed"

        async with self.engine.begin() as conn:
            if valid:
                await entry.loader(conn, valid)
            if rejects:
                await conn.execute(
                    text(
                        "INSERT INTO ingest_quarantine (run_id, source, payload, reason) "
                        "VALUES (:run_id, :source, cast(:payload AS jsonb), :reason)"
                    ),
                    [
                        {
                            "run_id": run_id,
                            "source": adapter_name,
                            "payload": json.dumps(reject.row),
                            "reason": reject.reason,
                        }
                        for reject in rejects
                    ],
                )
            await conn.execute(
                text(
                    "UPDATE ingest_runs SET status = :status, rows_in = :rows_in, "
                    "rows_ok = :rows_ok, rows_quarantined = :rows_quarantined, "
                    "finished_at = now() WHERE id = :run_id"
                ),
                {
                    "status": status,
                    "rows_in": len(valid) + len(rejects),
                    "rows_ok": len(valid),
                    "rows_quarantined": len(rejects),
                    "run_id": run_id,
                },
            )
        return csd.IngestReport(
            run_id=run_id,
            source=adapter_name,
            status=status,  # type: ignore[arg-type]
            rows_in=len(valid) + len(rejects),
            rows_ok=len(valid),
            rows_quarantined=len(rejects),
        )
