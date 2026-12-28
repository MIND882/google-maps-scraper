"""Optional reviews extraction helper (Go gmaps/reviews.go reference).

Google Maps extra-reviews RPC endpoints are undocumented and can change without
notice. Callers should treat missing extra reviews as partial enrichment rather
than failing the entire scrape job.
"""

from app.scraping.parsers.place_parser import _parse_reviews
from app.scraping.schemas import Review


def parse_extra_reviews_payload(raw_data: list[object]) -> list[Review]:
    """Defensively parse an already-fetched reviews payload list."""
    return _parse_reviews(raw_data)
