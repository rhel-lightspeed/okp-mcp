"""FastMCP server instance."""

# pyright: reportAttributeAccessIssue=false

import logging

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx

from fastmcp import Context
from fastmcp import FastMCP
from prometheus_client import CONTENT_TYPE_LATEST
from prometheus_client import generate_latest
from starlette.requests import Request
from starlette.responses import Response

from okp_mcp.config import CONFIG
from okp_mcp.outline import OutlineFetcher
from okp_mcp.request_id import RequestIDContextMiddleware


logger = logging.getLogger(__name__)


@dataclass
class AppContext:
    """Typed wrapper for lifespan context shared across tools."""

    http_client: httpx.AsyncClient
    solr_endpoint: str
    max_response_chars: int
    outline_fetcher: OutlineFetcher | None = None


@asynccontextmanager
async def _app_lifespan(server: FastMCP) -> AsyncGenerator[dict[str, AppContext]]:
    """Manage app lifecycle resources for tool execution."""
    solr_endpoint = CONFIG.solr_endpoint
    max_response_chars = CONFIG.max_response_chars
    html_mirror_url = CONFIG.html_mirror_url
    logger.info("SOLR endpoint: %s", solr_endpoint)
    # Status only: the mirror URL is an internal host, and an explicit
    # MCP_OKP_HTML_URL can carry credentials, so it must not reach the log at
    # the default INFO level.
    logger.info(
        "HTML mirror: %s",
        "enabled" if html_mirror_url else "disabled (outlines will omit section anchors)",
    )
    client = httpx.AsyncClient(timeout=30.0)
    try:
        yield {
            "app": AppContext(
                http_client=client,
                solr_endpoint=solr_endpoint,
                max_response_chars=max_response_chars,
                outline_fetcher=OutlineFetcher(html_mirror_url, client) if html_mirror_url else None,
            )
        }
    finally:
        await client.aclose()


def get_app_context(ctx: Context) -> AppContext:
    """Return typed application context from lifespan context."""
    return ctx.lifespan_context["app"]


mcp = FastMCP(
    "RHEL OKP Knowledge Base",
    instructions="Search the Red Hat documentation, CVEs, errata, solutions, and articles to answer RHEL questions.",
    lifespan=_app_lifespan,
    middleware=[RequestIDContextMiddleware()],
)

from okp_mcp.tools import *  # noqa: F403, E402 -- register tools


@mcp.custom_route("/metrics", methods=["GET"])
async def metrics_endpoint(request: Request) -> Response:
    """Expose Prometheus metrics for scraping."""
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
