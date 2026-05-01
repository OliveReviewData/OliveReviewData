from .crawler import OliveYoungReviewCrawler, CrawlResult, REVIEW_SORT_OPTIONS
from .parser import ReviewParser
from .exporter import ReviewExporter, SessionExporter
from .search import OliveYoungSearchCrawler, ProductInfo, SEARCH_SORT_OPTIONS
from .category_crawler import OliveYoungCategoryCrawler, CATEGORIES
from .db import SupabaseDB

# image_downloader 는 httpx 등 의존 — 패키지 로드 시 항상 필요하지 않도록 지연 import


def __getattr__(name: str):
    if name == "ProductImageDownloader":
        from .image_downloader import ProductImageDownloader

        return ProductImageDownloader
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = [
    "OliveYoungReviewCrawler",
    "CrawlResult",
    "REVIEW_SORT_OPTIONS",
    "ReviewParser",
    "ReviewExporter",
    "SessionExporter",
    "OliveYoungSearchCrawler",
    "ProductInfo",
    "SEARCH_SORT_OPTIONS",
    "OliveYoungCategoryCrawler",
    "CATEGORIES",
    "ProductImageDownloader",
    "SupabaseDB",
]
