"""Ingestion pipeline: adapters parse, contracts validate, loaders publish.

Re-exported for cross-package use: `import coresat.services.ingestion as csi`.
"""

from .adapters import (
    DailyPricesCsvAdapter as DailyPricesCsvAdapter,
)
from .adapters import (
    FundamentalsCsvAdapter as FundamentalsCsvAdapter,
)
from .adapters import (
    FundsCsvAdapter as FundsCsvAdapter,
)
from .adapters import (
    ISharesHoldingsCsvAdapter as ISharesHoldingsCsvAdapter,
)
from .adapters import (
    PdfAdapter as PdfAdapter,
)
from .adapters import (
    UniverseCsvAdapter as UniverseCsvAdapter,
)
from .download import (
    CatalogItem as CatalogItem,
)
from .download import (
    MarketDownloader as MarketDownloader,
)
from .download import (
    WebFetcher as WebFetcher,
)
from .download import (
    coverage as coverage,
)
from .download import (
    read_catalog as read_catalog,
)
from .market_adapters import (
    CapeCsvAdapter as CapeCsvAdapter,
)
from .market_adapters import (
    CftcJsonAdapter as CftcJsonAdapter,
)
from .market_adapters import (
    FredCsvAdapter as FredCsvAdapter,
)
from .market_adapters import (
    GepuXlsxAdapter as GepuXlsxAdapter,
)
from .market_adapters import (
    GprStataAdapter as GprStataAdapter,
)
from .market_adapters import (
    NewsSentimentXlsxAdapter as NewsSentimentXlsxAdapter,
)
from .market_adapters import (
    SnbCsvAdapter as SnbCsvAdapter,
)
from .market_adapters import (
    YahooFxAdapter as YahooFxAdapter,
)
from .market_adapters import (
    YahooSeriesAdapter as YahooSeriesAdapter,
)
from .pipeline import (
    IngestionPipeline as IngestionPipeline,
)
from .pipeline import (
    build_registry as build_registry,
)
from .seed import merge_fundamentals as merge_fundamentals
