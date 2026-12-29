"""Regression tests for the scraper's SSRF guard.

One case per bypass class, not one per spelling — the full list of forms a naive
implementation misses is in docs/security/0001-ssrf-scraper.md §5.
"""

from collections.abc import Callable

import httpx
import pytest

from app.services import scraper
from app.services.scraper import UnsafeUrlError, _assert_fetchable

REJECTED = [
    pytest.param("http://2130706433/", id="loopback-as-decimal"),
    pytest.param("http://[::ffff:169.254.169.254]/", id="metadata-as-ipv4-mapped-ipv6"),
    pytest.param("http://169.254.169.254/", id="cloud-metadata"),
    pytest.param("http://10.0.0.1/", id="rfc1918"),
    pytest.param("file:///etc/passwd", id="non-http-scheme"),
]


@pytest.mark.parametrize("url", REJECTED)
def test_rejects_non_public_targets(url: str) -> None:
    with pytest.raises(UnsafeUrlError):
        _assert_fetchable(url)


def test_allows_ordinary_public_url() -> None:
    _assert_fetchable("https://example.com/article")


# A public IP literal: the SSRF guard accepts it without a DNS lookup.
SOURCE_URL = "http://93.184.215.14/source"
PDF_MESSAGE = (
    "Ten adres prowadzi do pliku PDF, a system czyta tylko strony HTML. "
    "Skopiuj tekst z pliku i wklej go w pole źródła."
)
ARTICLE_SENTENCES = (
    "The city council approved the new tram line after a long debate on Tuesday. "
    "Construction is expected to start next spring and to take two years. "
    "Residents of the northern district have asked for the line for over a decade. "
)
PDF_BYTES = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"


def _article_html(extra_paragraph: str = "") -> bytes:
    return (
        "<html><head><title>Tram line</title></head><body><article><h1>Tram line</h1>"
        f"<p>{ARTICLE_SENTENCES}</p><p>{extra_paragraph}</p></article></body></html>"
    ).encode()


def _serve(serve_http_sync: Callable[..., None], content_type: str, body: bytes) -> None:
    serve_http_sync(
        lambda _request: httpx.Response(200, headers={"content-type": content_type}, content=body)
    )


async def _assert_refused_as_pdf() -> None:
    with pytest.raises(ValueError) as refusal:
        await scraper.extract_text_from_url(SOURCE_URL)

    assert str(refusal.value) == PDF_MESSAGE
    assert isinstance(refusal.value, scraper.PdfSourceError)
    assert refusal.value.code == "source_is_pdf"


@pytest.mark.parametrize(
    "content_type",
    [
        pytest.param("application/pdf", id="plain"),
        pytest.param("application/pdf; qs=0.001", id="with-parameters"),
        pytest.param("Application/PDF", id="other-letter-case"),
    ],
)
async def test_a_pdf_content_type_is_refused(
    serve_http_sync: Callable[..., None], content_type: str
) -> None:
    _serve(serve_http_sync, content_type, _article_html())

    await _assert_refused_as_pdf()


@pytest.mark.parametrize(
    "content_type",
    [
        pytest.param("text/html; charset=utf-8", id="labelled-html"),
        pytest.param("application/octet-stream", id="labelled-binary"),
    ],
)
async def test_a_pdf_body_is_refused_whatever_its_content_type(
    serve_http_sync: Callable[..., None], content_type: str
) -> None:
    _serve(serve_http_sync, content_type, PDF_BYTES)

    await _assert_refused_as_pdf()


async def test_html_that_mentions_the_pdf_signature_further_on_is_read(
    serve_http_sync: Callable[..., None],
) -> None:
    mention = "Every document of that kind begins with the %PDF- signature followed by a version."
    _serve(serve_http_sync, "text/html; charset=utf-8", _article_html(mention))

    extracted = await scraper.extract_text_from_url(SOURCE_URL)

    assert "approved the new tram line" in extracted["text"]
    assert "%PDF-" in extracted["text"]
