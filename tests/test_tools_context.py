"""Tests for tool context parameter and shared HTTP client wiring."""

# pyright: reportMissingImports=false

import inspect

from unittest.mock import AsyncMock
from unittest.mock import Mock
from unittest.mock import patch

import httpx
import pytest

import okp_mcp  # noqa: F401 -- triggers @mcp.tool registration

from okp_mcp import tools
from okp_mcp.config import ServerConfig
from okp_mcp.portal import _MAX_QUERIES
from okp_mcp.server import mcp
from okp_mcp.tools.document import _doc_id_filter
from okp_mcp.tools.document import _escape_solr_phrase
from okp_mcp.tools.document import _fetch_document_raw
from okp_mcp.tools.document import _fetch_document_with_query
from okp_mcp.tools.document import _format_document
from okp_mcp.tools.document import _normalize_doc_id
from okp_mcp.types import SolrDoc
from okp_mcp.types import SolrResponse
from okp_mcp.types import SolrResponseBody


_SOLR_ENDPOINT = ServerConfig().solr_endpoint


def test_all_mcp_tools_accept_ctx_parameter():
    """All MCP tool functions expose a context parameter for lifespan access."""
    tool_names = [
        "search_portal",
        "get_document",
        "run_code",
    ]

    for tool_name in tool_names:
        signature = inspect.signature(getattr(tools, tool_name))
        assert "ctx" in signature.parameters


async def test_fetch_document_raw_uses_provided_client_without_constructing_or_closing_it():
    """Provided client path in _fetch_document_raw bypasses client construction and closing."""
    response = Mock(spec=httpx.Response)
    response.raise_for_status.return_value = None
    response.json.return_value = {"response": {"numFound": 1, "docs": [{"id": "123"}]}}

    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.get = AsyncMock(return_value=response)
    mock_client.aclose = AsyncMock()

    with patch(
        "okp_mcp.tools.document.httpx.AsyncClient", side_effect=AssertionError("constructor should not be called")
    ):
        data = await _fetch_document_raw("/solutions/123", client=mock_client, solr_endpoint=_SOLR_ENDPOINT)

    mock_client.get.assert_awaited_once()
    mock_client.aclose.assert_not_awaited()
    assert data.response.numFound == 1


async def test_fetch_document_raw_creates_and_closes_client_when_not_provided():
    """Owned client path in _fetch_document_raw constructs and closes an AsyncClient."""
    response = Mock(spec=httpx.Response)
    response.raise_for_status.return_value = None
    response.json.return_value = {"response": {"numFound": 1, "docs": [{"id": "123"}]}}

    created_client = AsyncMock(spec=httpx.AsyncClient)
    created_client.get = AsyncMock(return_value=response)
    created_client.aclose = AsyncMock()

    with patch("okp_mcp.tools.document.httpx.AsyncClient", return_value=created_client) as client_ctor:
        data = await _fetch_document_raw("/solutions/123", solr_endpoint=_SOLR_ENDPOINT)

    client_ctor.assert_called_once_with(timeout=30.0)
    created_client.get.assert_awaited_once()
    created_client.aclose.assert_awaited_once()
    assert data.response.numFound == 1


async def test_fetch_document_with_query_passes_client_to_solr_query():
    """_fetch_document_with_query forwards explicit client through to _solr_query."""
    mock_client = AsyncMock(spec=httpx.AsyncClient)
    expected = SolrResponse(
        response=SolrResponseBody(numFound=1, docs=[SolrDoc(id="123")]),
    )

    with patch("okp_mcp.tools.document._solr_query", AsyncMock(return_value=expected)) as solr_query_mock:
        data = await _fetch_document_with_query(
            "/solutions/123", "kernel panic", client=mock_client, solr_endpoint=_SOLR_ENDPOINT
        )

    solr_query_mock.assert_awaited_once()
    assert solr_query_mock.await_args is not None
    kwargs = solr_query_mock.await_args.kwargs
    assert kwargs["client"] is mock_client
    assert kwargs["solr_endpoint"] == _SOLR_ENDPOINT
    assert data == expected


async def test_ctx_is_hidden_from_tool_input_schema():
    """MCP input schemas do not expose internal ctx parameters to clients."""
    tool_names = {
        "search_portal",
        "get_document",
        "run_code",
    }
    listed_tools = await mcp._list_tools()
    target_tools = [tool for tool in listed_tools if tool.name in tool_names]

    assert len(target_tools) == len(tool_names)
    for tool in target_tools:
        properties = tool.parameters.get("properties", {})
        required = tool.parameters.get("required", [])
        assert "ctx" not in properties
        assert "ctx" not in required


# --- _format_document budget tests ---


async def test_format_document_budget_truncates_large_content():
    """_format_document truncates output to max_chars when content exceeds budget."""
    paragraph = "kernel panic error trace dump occurs during boot sequence\n\n"
    huge_content = paragraph * 2000
    doc = SolrDoc(
        allTitle="Test Doc",
        documentKind="documentation",
        main_content=huge_content,
        view_uri="/test-doc",
    )
    data = SolrResponse()
    result = await _format_document(doc, data, "/test-doc", "kernel panic", max_chars=200)
    assert len(result) <= 400  # slack for truncation message
    assert "Content truncated" in result


async def test_format_document_uses_chunked_highlight_passages_for_documentation():
    """_format_document keeps highlight snippets as separate passages for large docs."""
    doc = SolrDoc(
        id="/documentation/en-us/rhel/9/html/configuring_networking/index.html",
        allTitle="Configuring networking",
        documentKind="documentation",
        view_uri="/documentation/en-us/rhel/9/html/configuring_networking/index",
        main_content="Long body text that should not be used when highlights are available.",
    )
    data = SolrResponse(
        highlighting={
            doc.id: {
                "main_content": [
                    "First <em>network</em> configuration snippet.",
                    "Second snippet about <em>routing</em>.",
                ]
            }
        }
    )

    result = await _format_document(doc, data, doc.view_uri, "network routing", max_chars=5000)

    assert "Relevant passages:" in result
    assert "Passage 1:" in result
    assert "Passage 2:" in result
    assert "First network configuration snippet." in result
    assert "Second snippet about routing." in result


async def test_format_document_falls_back_to_relevant_section_when_no_highlights():
    """_format_document falls back to extracted sections when highlighting is unavailable."""
    doc = SolrDoc(
        id="/documentation/en-us/rhel/9/html/using_systemd/index.html",
        allTitle="Using systemd",
        documentKind="documentation",
        view_uri="/documentation/en-us/rhel/9/html/using_systemd/index",
        main_content=(
            "intro\n\n"
            "systemd units manage services and targets across the operating system.\n\n"
            "debugging boot delays with systemd-analyze can identify slow units."
        ),
    )

    result = await _format_document(doc, SolrResponse(), doc.view_uri, "systemd analyze units", max_chars=5000)

    assert "Relevant passages:" not in result
    assert "Content:" in result
    assert "systemd units manage services" in result


async def test_format_document_non_documentation_keeps_flat_highlights():
    """_format_document keeps non-documentation highlights in the legacy flat format."""
    doc = SolrDoc(
        id="/solutions/123/index.html",
        allTitle="Kernel panic solution",
        documentKind="solution",
        view_uri="/solutions/123",
        main_content="Long solution body.",
    )
    data = SolrResponse(
        highlighting={
            doc.id: {
                "main_content": [
                    "First <em>kernel</em> snippet.",
                    "Second snippet about <em>panic</em>.",
                ]
            }
        }
    )

    result = await _format_document(doc, data, doc.view_uri, "kernel panic", max_chars=5000)

    assert "Relevant passages:" not in result
    assert "Content:" in result
    assert "First kernel snippet. ... Second snippet about panic." in result


async def test_format_document_documentation_budget_uses_remaining_space():
    """_format_document limits passage output to the true remaining response budget."""
    doc = SolrDoc(
        id="/documentation/en-us/rhel/9/html/networking/index.html",
        allTitle="X" * 180,
        documentKind="documentation",
        view_uri="/documentation/en-us/rhel/9/html/networking/index",
        main_content="Long body text.",
    )
    data = SolrResponse(
        highlighting={
            doc.id: {
                "main_content": [
                    "First <em>network</em> snippet with enough detail to consume budget.",
                    "Second snippet that should be excluded when the remaining budget is small.",
                ]
            }
        }
    )

    result = await _format_document(doc, data, doc.view_uri, "network", max_chars=320)

    assert "Relevant passages:" in result
    assert "Passage 1:" in result
    assert "Passage 2:" not in result


async def test_format_document_falls_back_when_highlights_clean_to_empty():
    """_format_document falls back when highlight cleanup leaves no usable snippets."""
    doc = SolrDoc(
        id="/documentation/en-us/rhel/9/html/virtualization/index.html",
        allTitle="Virtualization guide",
        documentKind="documentation",
        view_uri="/documentation/en-us/rhel/9/html/virtualization/index",
        main_content=(
            "intro\n\nConfiguring KVM virtualization on RHEL systems.\n\nUse virsh to inspect virtual machines."
        ),
    )
    data = SolrResponse(
        highlighting={
            doc.id: {
                "main_content": [
                    "RHV is <em>commonly used</em> and fully supported.",
                ]
            }
        }
    )

    result = await _format_document(doc, data, doc.view_uri, "kvm virtualization", max_chars=5000)

    assert "Relevant passages:" not in result
    assert "Content:" in result
    assert "commonly used and fully supported" not in result
    assert any(
        paragraph in result
        for paragraph in [
            "Configuring KVM virtualization on RHEL systems.",
            "Use virsh to inspect virtual machines.",
        ]
    )


# --- _normalize_doc_id tests ---


@pytest.mark.parametrize(
    ("doc_id", "expected"),
    [
        pytest.param(
            "https://access.redhat.com/documentation/en-us/rhel/9/html/configuring_networking/index",
            "/documentation/en-us/rhel/9/html/configuring_networking/index",
            id="full_url_stripped",
        ),
        pytest.param(
            "http://access.redhat.com/solutions/12345",
            "/solutions/12345",
            id="http_url_stripped",
        ),
        pytest.param(
            "https://access.redhat.com/docs/page?foo=bar#section",
            "/docs/page",
            id="query_and_fragment_stripped",
        ),
        pytest.param(
            "/documentation/en-us/rhel/9/html/configuring_networking/index",
            "/documentation/en-us/rhel/9/html/configuring_networking/index",
            id="path_unchanged",
        ),
        pytest.param("RHSA-2022:4915", "RHSA-2022:4915", id="errata_id_unchanged"),
        pytest.param(
            "https://example.com/docs/page",
            "https://example.com/docs/page",
            id="other_domain_unchanged",
        ),
        pytest.param(
            "https://access.redhat.com.evil.tld/phish",
            "https://access.redhat.com.evil.tld/phish",
            id="lookalike_domain_rejected",
        ),
    ],
)
def test_normalize_doc_id(doc_id: str, expected: str):
    """_normalize_doc_id correctly strips access.redhat.com URLs and rejects imposters."""
    assert _normalize_doc_id(doc_id) == expected


@pytest.mark.parametrize(
    ("doc_base_url", "doc_id", "expected"),
    [
        pytest.param(
            "https://docs.example.com",
            "https://docs.example.com/documentation/en-us/rhel/9/guide",
            "/documentation/en-us/rhel/9/guide",
            id="configured_host_stripped",
        ),
        pytest.param(
            "https://docs.example.com",
            "https://access.redhat.com/solutions/12345",
            "/solutions/12345",
            id="access_redhat_com_still_stripped",
        ),
        pytest.param(
            "https://docs.example.com",
            "https://docs.example.com.evil.tld/phish",
            "https://docs.example.com.evil.tld/phish",
            id="configured_lookalike_rejected",
        ),
        pytest.param(
            "https://proxy.example.com/okp",
            "https://proxy.example.com/okp/errata/RHSA-2024:1234/",
            "/errata/RHSA-2024:1234/",
            id="path_prefix_stripped",
        ),
        pytest.param(
            "https://proxy.example.com/okp",
            "https://proxy.example.com/okpx/solutions/1",
            "https://proxy.example.com/okpx/solutions/1",
            id="prefix_must_end_at_a_segment",
        ),
        pytest.param(
            "https://proxy.example.com/okp",
            "https://proxy.example.com/other/solutions/1",
            "https://proxy.example.com/other/solutions/1",
            id="path_outside_prefix_unchanged",
        ),
        pytest.param(
            "https://docs.example.com",
            "https://docs.example.com:443/solutions/1",
            "/solutions/1",
            id="explicit_default_port_matches",
        ),
        pytest.param(
            "https://docs.example.com:8443",
            "https://docs.example.com:8443/solutions/1",
            "/solutions/1",
            id="custom_port_matches",
        ),
        pytest.param(
            "https://docs.example.com:8443",
            "https://docs.example.com/solutions/1",
            "https://docs.example.com/solutions/1",
            id="wrong_port_unchanged",
        ),
        pytest.param(
            "https://docs.example.com",
            "https://docs.example.com:notaport/solutions/1",
            "https://docs.example.com:notaport/solutions/1",
            id="malformed_port_unchanged",
        ),
    ],
)
def test_normalize_doc_id_accepts_configured_doc_base_url(doc_base_url: str, doc_id: str, expected: str):
    """Links the tools emit on a configured doc_base_url round-trip back to Solr paths."""
    with patch("okp_mcp.tools.document.CONFIG", ServerConfig(doc_base_url=doc_base_url)):
        assert _normalize_doc_id(doc_id) == expected


# --- _escape_solr_phrase tests ---


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param("simple", "simple", id="plain_text"),
        pytest.param('has"quote', 'has\\"quote', id="double_quote_escaped"),
        pytest.param("has\\backslash", "has\\\\backslash", id="backslash_escaped"),
        pytest.param('both\\"chars', 'both\\\\\\"chars', id="both_escaped"),
    ],
)
def test_escape_solr_phrase(value: str, expected: str):
    """_escape_solr_phrase escapes backslashes and double quotes for Lucene."""
    assert _escape_solr_phrase(value) == expected


# --- _doc_id_filter tests ---


@pytest.mark.parametrize(
    ("doc_id", "expected_id", "expected_view_uri"),
    [
        pytest.param(
            "/documentation/en-us/rhel/9",
            'id:"/documentation/en-us/rhel/9"',
            'view_uri:"/documentation/en-us/rhel/9"',
            id="path_filter",
        ),
        pytest.param(
            "RHSA-2022:4915",
            'id:"RHSA-2022:4915"',
            'view_uri:"RHSA-2022:4915"',
            id="errata_filter",
        ),
        pytest.param(
            'inject"attempt',
            'id:"inject\\"attempt"',
            'view_uri:"inject\\"attempt"',
            id="quote_escaped",
        ),
    ],
)
def test_doc_id_filter(doc_id: str, expected_id: str, expected_view_uri: str):
    """_doc_id_filter produces an OR filter with properly escaped values."""
    result = _doc_id_filter(doc_id)
    assert expected_id in result
    assert expected_view_uri in result
    assert " OR " in result


# --- get_document tool-level integration test ---


async def test_get_document_normalizes_full_url():
    """get_document accepts a full access.redhat.com URL and normalizes it before querying Solr."""
    full_url = "https://access.redhat.com/documentation/en-us/rhel/9/html/configuring_networking/index"
    expected_path = "/documentation/en-us/rhel/9/html/configuring_networking/index"

    mock_ctx = Mock()
    mock_app = Mock()
    mock_app.http_client = AsyncMock(spec=httpx.AsyncClient)
    mock_app.solr_endpoint = _SOLR_ENDPOINT
    mock_app.max_response_chars = 5000
    mock_app.outline_fetcher = None

    with (
        patch("okp_mcp.tools.document.get_app_context", return_value=mock_app),
        patch("okp_mcp.tools.document._fetch_document_raw", new_callable=AsyncMock) as mock_fetch,
    ):
        mock_fetch.return_value = SolrResponse(
            response=SolrResponseBody(
                numFound=1,
                docs=[SolrDoc(allTitle="Test", documentKind="documentation")],
            ),
        )
        await tools.get_document(mock_ctx, full_url)

        # The normalized path (not the full URL) should reach the fetch function.
        call_args = mock_fetch.call_args
        assert call_args[0][0] == expected_path


# --- search_portal multi-query validation tests ---


class TestSearchPortalQueryValidation:
    """Verify search_portal input normalization: str vs. list, empty filtering, capping."""

    async def test_empty_string_returns_error(self):
        """Empty string query returns a user-friendly error without calling Solr."""
        result = await tools.search_portal(Mock(), "")
        assert "Please provide" in result

    async def test_whitespace_only_string_returns_error(self):
        """Whitespace-only query returns a user-friendly error."""
        result = await tools.search_portal(Mock(), "   ")
        assert "Please provide" in result

    async def test_empty_list_returns_error(self):
        """Empty list returns a user-friendly error."""
        result = await tools.search_portal(Mock(), [])
        assert "Please provide" in result

    async def test_list_of_empty_strings_returns_error(self):
        """List containing only empty/whitespace strings returns an error."""
        result = await tools.search_portal(Mock(), ["", "  ", ""])
        assert "Please provide" in result

    async def test_single_string_uses_single_query_path(self):
        """A plain string routes through _run_portal_search, not _run_multi_query_search."""
        mock_ctx = Mock()
        mock_app = Mock()
        mock_app.http_client = AsyncMock(spec=httpx.AsyncClient)
        mock_app.solr_endpoint = _SOLR_ENDPOINT
        mock_app.max_response_chars = 30_000

        with (
            patch("okp_mcp.tools.search.get_app_context", return_value=mock_app),
            patch("okp_mcp.tools.search._run_portal_search", new_callable=AsyncMock) as mock_single,
            patch("okp_mcp.tools.search._run_multi_query_search", new_callable=AsyncMock) as mock_multi,
        ):
            mock_single.return_value = ([], False)
            await tools.search_portal(mock_ctx, "firewalld zones")

        mock_single.assert_awaited_once()
        mock_multi.assert_not_awaited()

    async def test_list_with_one_entry_uses_single_query_path(self):
        """A single-element list routes through _run_portal_search for efficiency."""
        mock_ctx = Mock()
        mock_app = Mock()
        mock_app.http_client = AsyncMock(spec=httpx.AsyncClient)
        mock_app.solr_endpoint = _SOLR_ENDPOINT
        mock_app.max_response_chars = 30_000

        with (
            patch("okp_mcp.tools.search.get_app_context", return_value=mock_app),
            patch("okp_mcp.tools.search._run_portal_search", new_callable=AsyncMock) as mock_single,
            patch("okp_mcp.tools.search._run_multi_query_search", new_callable=AsyncMock) as mock_multi,
        ):
            mock_single.return_value = ([], False)
            await tools.search_portal(mock_ctx, ["firewalld zones"])

        mock_single.assert_awaited_once()
        mock_multi.assert_not_awaited()

    async def test_multiple_queries_use_multi_query_path(self):
        """Two or more queries route through _run_multi_query_search."""
        mock_ctx = Mock()
        mock_app = Mock()
        mock_app.http_client = AsyncMock(spec=httpx.AsyncClient)
        mock_app.solr_endpoint = _SOLR_ENDPOINT
        mock_app.max_response_chars = 30_000

        with (
            patch("okp_mcp.tools.search.get_app_context", return_value=mock_app),
            patch("okp_mcp.tools.search._run_portal_search", new_callable=AsyncMock) as mock_single,
            patch("okp_mcp.tools.search._run_multi_query_search", new_callable=AsyncMock) as mock_multi,
        ):
            mock_multi.return_value = ([], False)
            await tools.search_portal(mock_ctx, ["firewalld zones", "firewall-cmd examples"])

        mock_single.assert_not_awaited()
        mock_multi.assert_awaited_once()

    async def test_queries_capped_at_max(self):
        """Excess queries beyond _MAX_QUERIES are silently dropped."""
        mock_ctx = Mock()
        mock_app = Mock()
        mock_app.http_client = AsyncMock(spec=httpx.AsyncClient)
        mock_app.solr_endpoint = _SOLR_ENDPOINT
        mock_app.max_response_chars = 30_000

        too_many = [f"query {i}" for i in range(_MAX_QUERIES + 5)]

        with (
            patch("okp_mcp.tools.search.get_app_context", return_value=mock_app),
            patch("okp_mcp.tools.search._run_multi_query_search", new_callable=AsyncMock) as mock_multi,
        ):
            mock_multi.return_value = ([], False)
            await tools.search_portal(mock_ctx, too_many)

        # Only _MAX_QUERIES should reach the multi-query function.
        passed_queries = mock_multi.call_args[0][0]
        assert len(passed_queries) == _MAX_QUERIES

    async def test_empty_entries_filtered_from_list(self):
        """Empty/whitespace entries in a list are stripped before routing."""
        mock_ctx = Mock()
        mock_app = Mock()
        mock_app.http_client = AsyncMock(spec=httpx.AsyncClient)
        mock_app.solr_endpoint = _SOLR_ENDPOINT
        mock_app.max_response_chars = 30_000

        with (
            patch("okp_mcp.tools.search.get_app_context", return_value=mock_app),
            patch("okp_mcp.tools.search._run_portal_search", new_callable=AsyncMock) as mock_single,
        ):
            mock_single.return_value = ([], False)
            # Two empties + one real query = single-query path
            await tools.search_portal(mock_ctx, ["", "firewalld zones", "  "])

        mock_single.assert_awaited_once()
        passed_query = mock_single.call_args[0][0]
        assert passed_query == "firewalld zones"

    async def test_integer_query_returns_error(self):
        """Non-string query (e.g. int) returns a friendly type error."""
        result = await tools.search_portal(Mock(), 123)  # type: ignore[arg-type]  -- testing runtime validation
        assert "must be a string" in result

    async def test_list_with_non_string_items_returns_error(self):
        """List containing non-string items returns a descriptive error."""
        result = await tools.search_portal(Mock(), ["valid query", 123, None])  # type: ignore[list-item]  -- testing runtime validation
        assert "non-string" in result
        assert "123" in result

    async def test_dict_query_returns_error(self):
        """Dict query returns a friendly type error."""
        result = await tools.search_portal(Mock(), {"q": "test"})  # type: ignore[arg-type]  -- testing runtime validation
        assert "must be a string" in result

    async def test_duplicate_queries_deduped(self):
        """Duplicate queries after stripping are deduped to avoid RRF vote inflation."""
        mock_ctx = Mock()
        mock_app = Mock()
        mock_app.http_client = AsyncMock(spec=httpx.AsyncClient)
        mock_app.solr_endpoint = _SOLR_ENDPOINT
        mock_app.max_response_chars = 30_000

        with (
            patch("okp_mcp.tools.search.get_app_context", return_value=mock_app),
            patch("okp_mcp.tools.search._run_portal_search", new_callable=AsyncMock) as mock_single,
        ):
            mock_single.return_value = ([], False)
            # "foo" and " foo " normalize to the same string.
            await tools.search_portal(mock_ctx, ["foo", " foo ", "foo"])

        # Should dedupe to single query, hitting single-query fast path.
        mock_single.assert_awaited_once()

    async def test_duplicate_queries_preserves_distinct(self):
        """Queries that are different after stripping are all kept."""
        mock_ctx = Mock()
        mock_app = Mock()
        mock_app.http_client = AsyncMock(spec=httpx.AsyncClient)
        mock_app.solr_endpoint = _SOLR_ENDPOINT
        mock_app.max_response_chars = 30_000

        with (
            patch("okp_mcp.tools.search.get_app_context", return_value=mock_app),
            patch("okp_mcp.tools.search._run_multi_query_search", new_callable=AsyncMock) as mock_multi,
        ):
            mock_multi.return_value = ([], False)
            await tools.search_portal(mock_ctx, ["foo", "bar"])

        passed_queries = mock_multi.call_args[0][0]
        assert passed_queries == ["foo", "bar"]
