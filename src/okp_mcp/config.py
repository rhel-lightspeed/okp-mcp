"""Server configuration via MCP_* environment variables and CLI arguments."""

import logging
import sys

from enum import StrEnum
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import AfterValidator
from pydantic import computed_field
from pydantic import Field
from pydantic import HttpUrl
from pydantic import SecretStr
from pydantic import TypeAdapter
from pydantic import UrlConstraints
from pydantic_settings import BaseSettings
from pydantic_settings import SettingsConfigDict
from starlette.middleware import Middleware as StarletteMiddleware

from okp_mcp.metrics import PrometheusMiddleware
from okp_mcp.request_id import RequestIDHeaderMiddleware


# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# English stopwords stripped client-side before sending queries to Solr.
# The core set is Lucene's StopAnalyzer list, shipped with Solr as
# lang/stopwords_en.txt (Apache License 2.0).  Common question words and
# function words are added because LLM-generated queries frequently start
# with "How do I...", "What is...", "Can I...", etc.
#
# We strip these client-side because the Solr deployment's text_general
# field type references an empty stopwords.txt, so StopFilterFactory is
# effectively a no-op for most queried fields (title, main_content,
# heading_h1/h2, content, portal_synopsis, allTitle).  Only
# text_en_splitting_tight (all_content) uses the real Lucene list.
STOP_WORDS: frozenset[str] = frozenset(
    {
        # Lucene StopAnalyzer core (lang/stopwords_en.txt)
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "but",
        "by",
        "for",
        "if",
        "in",
        "into",
        "is",
        "it",
        "no",
        "not",
        "of",
        "on",
        "or",
        "such",
        "that",
        "the",
        "their",
        "then",
        "there",
        "these",
        "they",
        "this",
        "to",
        "was",
        "will",
        "with",
        # Common question and function words (frequent in LLM queries)
        "can",
        "could",
        "do",
        "does",
        "has",
        "have",
        "how",
        "i",
        "long",
        "may",
        "should",
        "using",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "would",
    }
)


ACCESS_REDHAT_HOST = "access.redhat.com"
"""Host of the public portal whose paths OKP mirrors; get_document always accepts its links."""

_URL_NO_TRAILING_SLASH = TypeAdapter(Annotated[HttpUrl, UrlConstraints(preserve_empty_path=True)])


def _validate_url_parts(value: HttpUrl) -> HttpUrl:
    """Reject a query or fragment and drop a trailing slash from the path.

    Paths from Solr already start with ``/``, so a trailing slash here would put
    ``//`` in every link, and a query or fragment would be glued into the middle.
    """
    if value.query or value.fragment:
        raise ValueError("doc_base_url must not contain a query string or fragment")
    if value.path and value.path.endswith("/"):
        return _URL_NO_TRAILING_SLASH.validate_python(str(value).rstrip("/"))
    return value


DocsURL = Annotated[
    HttpUrl,
    UrlConstraints(preserve_empty_path=True),
    AfterValidator(_validate_url_parts),
]
"""An absolute http(s) URL with no query, fragment or trailing slash, used as a link base."""


class Transport(StrEnum):
    http = "http"
    sse = "sse"
    stdio = "stdio"
    streamable_http = "streamable-http"


class ServerConfig(BaseSettings):
    """MCP server settings from CLI arguments and MCP_* environment variables.

    Precedence (highest to lowest): CLI args > env vars > defaults.
    """

    model_config = SettingsConfigDict(
        env_prefix="MCP_",
        cli_prog_name="okp-mcp",
        cli_hide_none_type=True,
        cli_kebab_case=True,
        # Only parse CLI args when running okp-mcp from the command line,
        # not when importing the module.
        cli_parse_args=sys.argv[0].endswith("okp-mcp"),
    )

    transport: Transport = Field(
        default=Transport.streamable_http,
        description="Transport protocol",
    )
    host: str = Field(
        default="0.0.0.0",  # noqa: S104 — intentional for container networking
        description="Host to bind to for HTTP transports",
    )
    port: int = Field(
        default=8000,
        description="Port to bind to for HTTP transports",
    )
    log_level: str = Field(
        default="INFO",
        description="Log level (DEBUG, INFO, WARNING, ERROR, CRITICAL)",
    )
    solr_url: str = Field(
        default="http://localhost:8983",
        description="Base URL of the Solr instance",
    )
    okp_html_url: str = Field(
        default="",
        description="Base URL of the OKP HTML mirror, used to read real section anchors for "
        "get_document outlines. Defaults to the solr_url host on port 8080, which is where the "
        "OKP appliance serves it. Set to a bare '-' to disable the lookup and fall back to a "
        "title-only outline.",
    )
    doc_base_url: DocsURL = Field(
        default=TypeAdapter(DocsURL).validate_python(f"https://{ACCESS_REDHAT_HOST}"),
        description="Scheme and host prepended to document paths in the links tools return. "
        "Disconnected deployments set this to their OKP web server (for example "
        "https://docs.example.com) so the links open locally; OKP serves every document at the "
        "same path as access.redhat.com. get_document accepts links on this host as well as on "
        "access.redhat.com.",
    )
    max_response_chars: int = Field(
        default=30_000,
        ge=1,
        description="Maximum characters in a single tool response",
    )
    glitchtip_dsn: SecretStr | None = Field(
        default=None,
        description="GlitchTip/Sentry DSN for exception reporting",
    )
    stateless_http: bool = Field(
        default=True,
        description="Run in stateless mode (new transport per request, no session tracking). "
        "Eliminates sticky session requirement when multiple clients share one endpoint. "
        "Only applies to streamable-http transport. Set to false to restore stateful sessions.",
    )
    exclude_kbase: bool = Field(
        default=False,
        description="Exclude kbase documents (solutions and articles) from search results. "
        "Intended for disconnected (offline) deployments where kbase content is unavailable. "
        "When enabled, adds fq=-documentKind:(solution OR article) to the main Solr query.",
    )

    @computed_field
    @property
    def solr_endpoint(self) -> str:
        """Solr select endpoint derived from solr_url."""
        return f"{self.solr_url}/solr/portal/select"

    @computed_field
    @property
    def html_mirror_url(self) -> str:
        """Base URL of the OKP HTML mirror, or empty when the lookup is disabled.

        The OKP appliance serves the rendered documentation over httpd on 8080
        from the same host as Solr, so the default is derived rather than
        configured. ``okp_html_url='-'`` opts out, and an unreachable mirror
        degrades to a title-only outline rather than failing the tool call.
        """
        if self.okp_html_url == "-":
            return ""
        if self.okp_html_url:
            return self.okp_html_url.rstrip("/")

        parsed = urlsplit(self.solr_url)
        if not parsed.hostname:
            return ""
        # urlsplit strips the brackets an IPv6 literal needs back before a port
        # can be appended, so restore them rather than emitting a URL httpx
        # cannot parse.
        host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        return f"{parsed.scheme or 'http'}://{host}:8080"

    @property
    def transport_kwargs(self) -> dict[str, str | int | bool | list[StarletteMiddleware]]:
        """Keyword arguments to pass to `mcp.run()` for the configured transport."""
        result: dict[str, str | int | bool | list[StarletteMiddleware]] = {}
        if self.transport in {Transport.streamable_http, Transport.sse}:
            result["host"] = self.host
            result["port"] = self.port
            result["middleware"] = [
                StarletteMiddleware(PrometheusMiddleware),
                StarletteMiddleware(RequestIDHeaderMiddleware),
            ]
        if self.transport == Transport.streamable_http and self.stateless_http:
            result["stateless_http"] = True

        return result


CONFIG = ServerConfig()
