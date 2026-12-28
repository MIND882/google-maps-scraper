"""Tests for optional website email extraction (P3)."""

from app.scraping.jobs.email_extractor import extract_emails_from_html, normalize_website_url


def test_normalize_google_redirect_url() -> None:
    raw = "https://www.google.com/url?q=https%3A%2F%2Fexample.com%2Fcontact&sa=D"
    assert normalize_website_url(raw) == "https://example.com/contact"


def test_extract_emails_prefers_mailto() -> None:
    html = """
    <html><body>
      <a href="mailto:Sales@Example.com?subject=Hi">Email</a>
      <p>Other text: fallback@example.com</p>
    </body></html>
    """
    assert extract_emails_from_html(html) == ["sales@example.com"]


def test_extract_emails_regex_fallback_filters_assets() -> None:
    html = """
    <div>
      <img src="logo@2x.png">
      <p>Reach us at hello@company.io or support@company.io</p>
    </div>
    """
    assert extract_emails_from_html(html) == ["hello@company.io", "support@company.io"]
