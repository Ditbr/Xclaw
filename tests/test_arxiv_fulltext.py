"""Offline tests for selecting and extracting bounded arXiv paper sections."""

import logging
import sys
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from xclaw.config import Settings
from xclaw.models import RawItem, SourceType
from xclaw.pipeline import arxiv_fulltext, ingest

PAPER_ID = "2612.00001v2"
ARXIV_HTML = f"https://arxiv.org/html/{PAPER_ID}"
AR5IV_HTML = f"https://ar5iv.labs.arxiv.org/html/{PAPER_ID}"
ARXIV_PDF = f"https://arxiv.org/pdf/{PAPER_ID}.pdf"
METHOD = "We used transaction logs to measure the number of repeated operations. " * 20


@pytest.fixture(autouse=True)
def reset_fulltext_state():
    arxiv_fulltext.reset_arxiv_fulltext_state()
    yield
    arxiv_fulltext.reset_arxiv_fulltext_state()


@pytest.fixture
def paper():
    return RawItem(
        source_id="arxiv",
        source_type=SourceType.ARXIV,
        external_id=PAPER_ID,
        url=f"https://arxiv.org/abs/{PAPER_ID}",
        title="Replay evaluation",
        summary="An abstract.",
        content="An abstract.",
    )


@pytest.mark.parametrize(
    ("url", "extra", "expected"),
    [
        (f"https://arxiv.org/abs/{PAPER_ID}?from=rss", {}, PAPER_ID),
        ("http://www.arxiv.org/pdf/2601.1234", {}, "2601.1234"),
        ("https://export.arxiv.org/pdf/hep-th/9901001v3.pdf", {}, "hep-th/9901001v3"),
        ("https://ar5iv.labs.arxiv.org/html/math.GT/0309136", {}, "math.GT/0309136"),
        ("https://example.com/paper", {"pdf_url": ARXIV_PDF}, PAPER_ID),
        (f"https://example.com/abs/{PAPER_ID}", {}, None),
        (f"https://arxiv.org.example.com/abs/{PAPER_ID}", {}, None),
        (f"https://arxiv.org@www.example.com/abs/{PAPER_ID}", {}, None),
        (f"https://arxiv.org/about/{PAPER_ID}", {}, None),
        (f"https://arxiv.org/abs/{PAPER_ID}.pdf", {}, None),
        (f"https://arxiv.org/abs/{PAPER_ID}/extra", {}, None),
        ("https://arxiv.org/abs/2612.00001v", {"pdf_url": 1}, None),
        ("https://arxiv.org/abs/hep-th/99010", {}, None),
    ],
)
def test_extract_arxiv_id_requires_canonical_host_and_path(paper, url, extra, expected):
    item = paper.model_copy(update={"url": url, "extra": extra})
    assert arxiv_fulltext.extract_arxiv_id(item) == expected


def test_extract_arxiv_html_keeps_paper_sections():
    html = """
    <html><head><title>Browser title</title></head><body>
    <p>Outside the main content.</p><main><p>Outside the article.</p>
      <article>
        <header>Banner</header><nav><p>Link<p>Another link</nav>
        <h1>Replay &amp; recovery</h1>
        <h2>Abstract</h2><p>Recover work   after a failure.</p>
        <div class="ltx_page_navbar">Page links</div>
        <div class="ltx_bibliography">Unheaded bibliography noise</div>
        <section><h2><span class="ltx_role_refnum">2</span> Method</h2>
        <p>We persist a <b>cursor</b> for each task.</p></section>
        <h3>Experiments</h3><p>The runtime recovered <em>all</em> tasks.</p>
        <h4>Stress test</h4><p>Four workers ran in parallel.</p>
        <svg><text>SVG text</text></svg><script>Script</script><style>Style</style>
        <noscript>Script fallback</noscript><aside>Related content</aside>
        <div class="ltx_toc">Table of contents</div>
        <div class="ltx_page_footer">LaTeXML footer</div><footer>Site footer</footer>
        <section class="ltx_bibliography"><h2>8. References</h2><p>A citation</p></section>
        <h2>Appendix</h2><p>Appendix text.</p>
      </article>
    </main></body></html>
    """
    expected = (
        "## Replay & recovery\n\n## Abstract\n\nRecover work after a failure.\n\n"
        "## Method\n\nWe persist a cursor for each task.\n\n"
        "## Experiments\n\nThe runtime recovered all tasks.\n\n"
        "## Stress test\n\nFour workers ran in parallel."
    )
    assert arxiv_fulltext.extract_arxiv_html_sections(html) == expected
    capped = arxiv_fulltext.extract_arxiv_html_sections(html, max_chars=67)
    assert len(capped) <= 67
    assert expected.startswith(capped)
    assert capped == capped.rstrip()


@pytest.mark.parametrize("boundary", ["References", "5 Bibliography", "7. Acknowledgements"])
def test_extract_arxiv_html_keeps_main_or_body_until_back_matter(boundary):
    sections = f"<h2>Conclusion</h2><p>Results persisted.</p><h2>{boundary}</h2><p>Ignored.</p>"
    expected = "## Conclusion\n\nResults persisted."
    assert arxiv_fulltext.extract_arxiv_html_sections(f"<body>{sections}</body>") == expected
    assert (
        arxiv_fulltext.extract_arxiv_html_sections(
            f"<p>Site text</p><main>{sections}</main><p>After main</p>"
        )
        == expected
    )


def test_extract_arxiv_pdf_limits_pages_characters_and_reference_section(monkeypatch):
    pages = [Mock(), Mock(), Mock()]
    pages[0].extract_text.return_value = "Method\n  Record     the cursor.\n\n"
    pages[1].extract_text.return_value = "Experiments\n100 trials\n5. Bibliography\nA citation"
    reader = Mock(return_value=SimpleNamespace(pages=pages))
    monkeypatch.setitem(sys.modules, "pypdf", SimpleNamespace(PdfReader=reader))

    assert arxiv_fulltext.extract_arxiv_pdf_sections(b"pdf") == (
        "Method\nRecord the cursor.\nExperiments\n100 trials"
    )
    stream = reader.call_args.args[0]
    assert isinstance(stream, BytesIO) and stream.getvalue() == b"pdf"
    pages[2].extract_text.assert_not_called()
    pages[1].extract_text.reset_mock()
    assert arxiv_fulltext.extract_arxiv_pdf_sections(b"pdf", max_pages=1) == (
        "Method\nRecord the cursor."
    )
    assert arxiv_fulltext.extract_arxiv_pdf_sections(b"pdf", max_chars=15) == "Method\nRecord"
    pages[1].extract_text.assert_not_called()


def test_extract_arxiv_pdf_handles_missing_parser_and_unreadable_pdf(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "pypdf", None)
    assert arxiv_fulltext.extract_arxiv_pdf_sections(b"pdf") == ""
    reader = Mock(side_effect=ValueError("untrusted parser details"))
    monkeypatch.setitem(sys.modules, "pypdf", SimpleNamespace(PdfReader=reader))
    assert arxiv_fulltext.extract_arxiv_pdf_sections(b"pdf") == ""
    assert "ValueError" in caplog.text
    assert "untrusted parser details" not in caplog.text


@pytest.mark.parametrize(
    ("result_source", "expected_urls"),
    [
        ("arxiv_html", [ARXIV_HTML]),
        ("ar5iv_html", [ARXIV_HTML, AR5IV_HTML]),
        ("arxiv_pdf", [ARXIV_HTML, AR5IV_HTML, ARXIV_PDF]),
        (None, [ARXIV_HTML, AR5IV_HTML, ARXIV_PDF]),
    ],
)
async def test_fetch_arxiv_fulltext_tries_sources_in_order(
    paper,
    monkeypatch,
    caplog,
    result_source,
    expected_urls,
):
    settings = Settings(
        _env_file=None, http_timeout_seconds=30, arxiv_fulltext_enabled=True,
        outbound_proxy_url="http://proxy.example.test",
    )
    calls = []
    sources = {ARXIV_HTML: "arxiv_html", AR5IV_HTML: "ar5iv_html", ARXIV_PDF: "arxiv_pdf"}

    def respond(request):
        url = str(request.url)
        calls.append(url)
        assert request.extensions["timeout"]["read"] == 12.0
        if sources[url] == result_source:
            return httpx.Response(200, text=f"<main><p>{METHOD}</p></main>")
        if url == ARXIV_HTML:
            return httpx.Response(404)
        if url == AR5IV_HTML:
            return httpx.Response(200, text="<article>Abstract only.</article>")
        raise httpx.ReadTimeout("untrusted network details", request=request)

    pdf = Mock(return_value=METHOD.strip())
    monkeypatch.setattr(arxiv_fulltext, "extract_arxiv_pdf_sections", pdf)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await arxiv_fulltext.fetch_arxiv_fulltext(paper, settings, client=client)
    assert calls == expected_urls
    if result_source is None:
        assert result is None
        assert "ReadTimeout: timeout" in caplog.text
        assert "untrusted network details" not in caplog.text
    else:
        assert result == (METHOD.strip(), result_source)
    if result_source == "arxiv_pdf":
        assert pdf.call_args.kwargs == {"max_chars": settings.arxiv_fulltext_max_chars}
    else:
        pdf.assert_not_called()


async def test_fetch_arxiv_fulltext_passes_public_fetch_limits_and_degrades_on_parse_error(
    paper,
    monkeypatch,
    caplog,
):
    calls = []

    async def public_fetch(url, *, timeout_seconds, max_bytes):
        calls.append((url, timeout_seconds, max_bytes))
        return b"body"

    def parse_error(*args, **kwargs):
        raise ValueError("untrusted parsing details")

    monkeypatch.setattr(ingest, "fetch_public_https_bytes", public_fetch)
    monkeypatch.setattr(arxiv_fulltext, "extract_arxiv_html_sections", parse_error)
    monkeypatch.setattr(arxiv_fulltext, "extract_arxiv_pdf_sections", parse_error)
    settings = Settings(
        _env_file=None, http_timeout_seconds=3, arxiv_fulltext_enabled=True, outbound_proxy_url=" ",
    )
    assert await arxiv_fulltext.fetch_arxiv_fulltext(paper, settings) is None
    assert calls == [
        (ARXIV_HTML, 3, 3 * 1024 * 1024),
        (AR5IV_HTML, 3, 3 * 1024 * 1024),
        (ARXIV_PDF, 3, 8 * 1024 * 1024),
    ]
    assert caplog.text.count("ValueError: parse_error") == 3
    assert "untrusted parsing details" not in caplog.text


async def test_fetch_arxiv_fulltext_skips_oversized_responses(paper, monkeypatch):
    def respond(request):
        limit = 8 if str(request.url) == ARXIV_PDF else 3
        return httpx.Response(200, content=b"x" * (limit * 1024 * 1024 + 1))

    extract = Mock(return_value=METHOD)
    monkeypatch.setattr(arxiv_fulltext, "extract_arxiv_html_sections", extract)
    monkeypatch.setattr(arxiv_fulltext, "extract_arxiv_pdf_sections", extract)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        settings = Settings(_env_file=None, arxiv_fulltext_enabled=True)
        assert await arxiv_fulltext.fetch_arxiv_fulltext(paper, settings, client=client) is None
    extract.assert_not_called()


async def test_fetch_arxiv_fulltext_forwards_custom_timeout_and_proxy(paper, monkeypatch):
    async def public_fetch(url, *, timeout_seconds, max_bytes, proxy_url):
        assert url == ARXIV_HTML
        assert timeout_seconds == 4.5
        assert max_bytes == 3 * 1024 * 1024
        assert proxy_url == "http://proxy.example.test"
        return f"<main><p>{METHOD}</p></main>".encode()

    monkeypatch.setattr(ingest, "fetch_public_https_bytes", public_fetch)
    settings = Settings(
        _env_file=None, arxiv_fulltext_timeout_seconds=4.5,
        outbound_proxy_url=" http://proxy.example.test ",
    )
    assert await arxiv_fulltext.fetch_arxiv_fulltext(paper, settings) == (
        METHOD.strip(), "arxiv_html",
    )


@pytest.mark.parametrize(("error", "reason", "transient"), [
    (TimeoutError("untrusted details"), "timeout", True),
    (httpx.ConnectError("untrusted details"), "network_error", True),
    (ingest.IngestError("URL fetch timed out"), "timeout", True),
    (ingest.IngestError("Could not fetch the URL"), "network_error", True),
    (ingest.IngestError("Could not resolve the URL hostname"), "network_error", True),
    (ingest.IngestError("Server returned HTTP 404"), "http_404", False),
    (410, "http_410", False),
    (403, "http_403", False),
    (429, "http_429", True),
    (503, "http_503", True),
    (ingest.IngestError("Response exceeds the 3 MiB size limit"), "size_limit", False),
])
async def test_fetch_arxiv_fulltext_classifies_failures(
    paper, monkeypatch, caplog, error, reason, transient,
):
    async def public_fetch(url, **kwargs):
        if url == ARXIV_HTML:
            if isinstance(error, int):
                response = httpx.Response(error, request=httpx.Request("GET", url))
                raise httpx.HTTPStatusError(
                    "untrusted details", request=response.request, response=response,
                )
            raise error from ValueError("untrusted details")
        return f"<main><p>{METHOD}</p></main>".encode()

    monkeypatch.setattr(ingest, "fetch_public_https_bytes", public_fetch)
    settings = Settings(_env_file=None, arxiv_fulltext_failure_threshold=1)
    with caplog.at_level(logging.INFO, logger=arxiv_fulltext.__name__):
        assert await arxiv_fulltext.fetch_arxiv_fulltext(paper, settings) == (
            METHOD.strip(), "ar5iv_html",
        )
    [record] = [r for r in caplog.records if r.message.startswith("Could not enrich")]
    error_type = "HTTPStatusError" if isinstance(error, int) else type(error).__name__
    assert record.message == f"Could not enrich paper via arxiv_html ({error_type}: {reason})"
    if reason.startswith("http_") and not transient:
        assert record.levelno == logging.INFO
    else:
        assert record.levelno == logging.WARNING
    assert "untrusted details" not in caplog.text
    assert arxiv_fulltext.get_arxiv_fulltext_stats()["open_hosts"] == (
        ["arxiv.org"] if transient else []
    )


async def test_arxiv_fulltext_circuit_keeps_hosts_independent_and_recovers(
    paper, monkeypatch, caplog,
):
    now = 100.0
    calls = []
    recovered = False
    ar5iv_available = False

    async def public_fetch(url, **kwargs):
        calls.append(url)
        if url == AR5IV_HTML and not ar5iv_available:
            raise ingest.IngestError("Server returned HTTP 404")
        if url == AR5IV_HTML or recovered:
            return f"<main><p>{METHOD}</p></main>".encode()
        raise httpx.ReadTimeout("untrusted details")

    monkeypatch.setattr(ingest, "fetch_public_https_bytes", public_fetch)
    monkeypatch.setattr(arxiv_fulltext, "monotonic", lambda: now)
    settings = Settings(
        _env_file=None, arxiv_fulltext_failure_threshold=3, arxiv_fulltext_cooldown_seconds=10,
    )

    assert await arxiv_fulltext.fetch_arxiv_fulltext(paper, settings) is None
    assert calls == [ARXIV_HTML, AR5IV_HTML, ARXIV_PDF]
    assert await arxiv_fulltext.fetch_arxiv_fulltext(paper, settings) is None
    assert calls[-2:] == [ARXIV_HTML, AR5IV_HTML]
    assert arxiv_fulltext.get_arxiv_fulltext_stats()["open_hosts"] == ["arxiv.org"]

    caplog.clear()
    assert await arxiv_fulltext.fetch_arxiv_fulltext(paper, settings) is None
    assert calls[5:] == [AR5IV_HTML]
    assert not caplog.records
    ar5iv_available = True
    assert await arxiv_fulltext.fetch_arxiv_fulltext(paper, settings) == (
        METHOD.strip(), "ar5iv_html",
    )
    assert arxiv_fulltext.get_arxiv_fulltext_stats() == {
        "attempted": 7, "succeeded": 1, "skipped_circuit_open": 4, "fallback_abstract": 3,
        "by_source": {
            "arxiv_html": {"attempted": 2, "succeeded": 0, "skipped_circuit_open": 2},
            "ar5iv_html": {"attempted": 4, "succeeded": 1, "skipped_circuit_open": 0},
            "arxiv_pdf": {"attempted": 1, "succeeded": 0, "skipped_circuit_open": 2},
        },
        "open_hosts": ["arxiv.org"],
    }

    now += 10.0
    recovered = True
    assert arxiv_fulltext.get_arxiv_fulltext_stats()["open_hosts"] == []
    assert await arxiv_fulltext.fetch_arxiv_fulltext(paper, settings) == (
        METHOD.strip(), "arxiv_html",
    )
    recovered = False
    assert await arxiv_fulltext.fetch_arxiv_fulltext(paper, settings) == (
        METHOD.strip(), "ar5iv_html",
    )
    assert calls[-3:] == [ARXIV_HTML, ARXIV_HTML, AR5IV_HTML]
    assert arxiv_fulltext.get_arxiv_fulltext_stats()["open_hosts"] == []


@pytest.mark.parametrize(
    ("updates", "enabled"),
    [
        ({}, False),
        ({"content": METHOD}, True),
        ({"source_type": SourceType.RSS}, True),
        ({"url": "https://example.com/paper"}, True),
    ],
)
async def test_fetch_arxiv_fulltext_skips_ineligible_items(paper, updates, enabled):
    item = paper.model_copy(update=updates)
    settings = Settings(_env_file=None, arxiv_fulltext_enabled=enabled)
    respond = Mock(side_effect=AssertionError("unexpected fetch"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        assert await arxiv_fulltext.fetch_arxiv_fulltext(item, settings, client=client) is None
    respond.assert_not_called()
    stats = arxiv_fulltext.get_arxiv_fulltext_stats()
    assert stats["attempted"] == stats["fallback_abstract"] == 0
