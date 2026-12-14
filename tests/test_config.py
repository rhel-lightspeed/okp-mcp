"""Tests for ServerConfig settings loading and validation."""

from unittest.mock import patch

import pytest

from pydantic import ValidationError
from pydantic_settings import CliApp

from okp_mcp.config import ServerConfig


def test_defaults():
    """All fields have sensible defaults when no env vars or CLI args are set."""
    config = ServerConfig()

    assert config.transport == "streamable-http"
    assert config.host == "0.0.0.0"
    assert config.port == 8000
    assert config.log_level == "INFO"
    assert config.solr_url == "http://localhost:8983"
    assert config.glitchtip_dsn is None


@pytest.mark.parametrize(
    "transport",
    ["stdio", "sse", "streamable-http"],
)
def test_valid_transports(transport):
    """All supported transport values are accepted."""
    config = ServerConfig(transport=transport)

    assert config.transport == transport


def test_invalid_transport_rejected():
    """Transport values outside the Literal choices raise ValidationError."""
    with pytest.raises(ValidationError, match="transport"):
        CliApp.run(ServerConfig, cli_args=["--transport", "websocket"])


def test_env_var_loading():
    """Settings are populated from MCP_* environment variables."""
    with patch.dict(
        "os.environ",
        {"MCP_TRANSPORT": "sse", "MCP_HOST": "127.0.0.1", "MCP_PORT": "9090"},
    ):
        config = ServerConfig()

    assert config.transport == "sse"
    assert config.host == "127.0.0.1"
    assert config.port == 9090


def test_env_var_invalid_transport():
    """Invalid transport from env var raises ValidationError."""
    with (
        patch.dict("os.environ", {"MCP_TRANSPORT": "websocket"}),
        pytest.raises(ValidationError, match="transport"),
    ):
        ServerConfig()


def test_cli_args_via_cli_app():
    """CliApp.run parses CLI arguments into ServerConfig."""
    config = CliApp.run(
        ServerConfig,
        cli_args=[
            "--transport",
            "sse",
            "--host",
            "127.0.0.1",
            "--port",
            "3000",
            "--glitchtip-dsn",
            "https://example.com/1",
        ],
    )

    assert config.transport == "sse"
    assert config.host == "127.0.0.1"
    assert config.port == 3000
    assert config.glitchtip_dsn is not None
    assert config.glitchtip_dsn.get_secret_value() == "https://example.com/1"


def test_cli_overrides_env_var():
    """CLI arguments take precedence over environment variables."""
    with patch.dict("os.environ", {"MCP_TRANSPORT": "streamable-http"}):
        config = CliApp.run(
            ServerConfig,
            cli_args=["--transport", "sse"],
        )

    assert config.transport == "sse"


def test_env_var_overrides_default():
    """Environment variables take precedence over field defaults."""
    with patch.dict("os.environ", {"MCP_PORT": "9999"}):
        config = ServerConfig()

    assert config.port == 9999


def test_glitchtip_dsn_from_env():
    """MCP_GLITCHTIP_DSN env var configures exception reporting."""
    with patch.dict("os.environ", {"MCP_GLITCHTIP_DSN": "https://glitchtip.example.com/1"}):
        config = ServerConfig()

    assert config.glitchtip_dsn is not None
    assert config.glitchtip_dsn.get_secret_value() == "https://glitchtip.example.com/1"


def test_glitchtip_dsn_is_masked_in_config_repr():
    """Configured GlitchTip DSNs are masked when config objects are represented."""
    config = ServerConfig(glitchtip_dsn="https://glitchtip.example.com/1")

    assert "https://glitchtip.example.com/1" not in repr(config)
    assert "**********" in repr(config)


def test_port_type_coercion():
    """Port value from env var string is coerced to int."""
    with patch.dict("os.environ", {"MCP_PORT": "4000"}):
        config = ServerConfig()

    assert config.port == 4000
    assert isinstance(config.port, int)


@pytest.mark.parametrize(
    ("solr_url", "expected_endpoint"),
    [
        ("http://localhost:8983", "http://localhost:8983/solr/portal/select"),
        ("http://rhel-okp:8983", "http://rhel-okp:8983/solr/portal/select"),
        ("http://custom:9999", "http://custom:9999/solr/portal/select"),
    ],
)
def test_solr_endpoint_derived_from_url(solr_url, expected_endpoint):
    """solr_endpoint computed field is derived from solr_url."""
    config = ServerConfig(solr_url=solr_url)

    assert config.solr_endpoint == expected_endpoint


def test_solr_url_from_env():
    """MCP_SOLR_URL env var populates solr_url and solr_endpoint."""
    with patch.dict("os.environ", {"MCP_SOLR_URL": "http://remote:1234"}):
        config = ServerConfig()

    assert config.solr_url == "http://remote:1234"
    assert config.solr_endpoint == "http://remote:1234/solr/portal/select"


def test_max_response_chars_default():
    """max_response_chars defaults to 30000."""
    config = ServerConfig()
    assert config.max_response_chars == 30_000


def test_max_response_chars_env_override():
    """MCP_MAX_RESPONSE_CHARS environment variable overrides the default."""
    with patch.dict("os.environ", {"MCP_MAX_RESPONSE_CHARS": "20000"}):
        config = ServerConfig()
    assert config.max_response_chars == 20_000


@pytest.mark.parametrize("bad_value", [0, -1, -100])
def test_max_response_chars_rejects_non_positive(bad_value):
    """max_response_chars rejects zero and negative values at load time."""
    with pytest.raises(ValidationError, match="max_response_chars"):
        ServerConfig(max_response_chars=bad_value)


# --- stateless_http tests ---


def test_stateless_http_defaults_to_true():
    """Stateless mode is enabled by default."""
    config = ServerConfig()
    assert config.stateless_http is True


def test_stateless_http_disable_via_env_var():
    """MCP_STATELESS_HTTP=false env var disables stateless mode."""
    with patch.dict("os.environ", {"MCP_STATELESS_HTTP": "false"}):
        config = ServerConfig()
    assert config.stateless_http is False


def test_stateless_http_from_cli():
    """--stateless-http CLI argument controls stateless mode."""
    config = CliApp.run(ServerConfig, cli_args=["--stateless-http", "false"])
    assert config.stateless_http is False


@pytest.mark.parametrize(
    ("transport", "stateless_http", "expected_in_kwargs"),
    [
        ("streamable-http", True, True),
        ("streamable-http", False, False),
        ("http", True, False),
        ("sse", True, False),
        ("stdio", True, False),
    ],
)
def test_stateless_http_in_transport_kwargs(transport, stateless_http, expected_in_kwargs):
    """stateless_http only appears in transport_kwargs for streamable-http transport."""
    config = ServerConfig(transport=transport, stateless_http=stateless_http)
    kwargs = config.transport_kwargs
    assert ("stateless_http" in kwargs) == expected_in_kwargs


# --- html_mirror_url ---


def test_html_mirror_url_derived_from_solr_host():
    """The OKP appliance serves the mirror on 8080 beside Solr, so derive it."""
    config = ServerConfig(solr_url="http://redhat-okp:8983")
    assert config.html_mirror_url == "http://redhat-okp:8080"


def test_html_mirror_url_explicit_override():
    """An explicit URL wins over the derived default."""
    config = ServerConfig(solr_url="http://redhat-okp:8983", okp_html_url="https://mirror.example/docs/")
    assert config.html_mirror_url == "https://mirror.example/docs"


def test_html_mirror_url_brackets_an_ipv6_host():
    """urlsplit strips the brackets an IPv6 literal needs before a port."""
    config = ServerConfig(solr_url="http://[2001:db8::1]:8983")
    assert config.html_mirror_url == "http://[2001:db8::1]:8080"


def test_html_mirror_url_opt_out():
    """'-' disables the lookup so outlines stay title-only."""
    assert ServerConfig(solr_url="http://redhat-okp:8983", okp_html_url="-").html_mirror_url == ""


def test_html_mirror_url_unparseable_solr_url():
    """A solr_url with no host disables the lookup rather than building junk."""
    assert ServerConfig(solr_url="not-a-url").html_mirror_url == ""


# --- doc_base_url ---


def test_doc_base_url_defaults_to_access_redhat_com():
    """Links keep pointing at access.redhat.com unless a deployment overrides it."""
    assert str(ServerConfig().doc_base_url) == "https://access.redhat.com"


def test_doc_base_url_from_env_drops_trailing_slash():
    """MCP_DOC_BASE_URL is read, and a trailing slash is dropped so links never get '//'."""
    with patch.dict("os.environ", {"MCP_DOC_BASE_URL": "https://docs.example.com/"}):
        config = ServerConfig()
    assert str(config.doc_base_url) == "https://docs.example.com"


def test_doc_base_url_keeps_a_path_prefix():
    """An OKP server published under a path prefix keeps that prefix in links."""
    assert (
        str(ServerConfig(doc_base_url="https://proxy.example.com/okp/").doc_base_url) == "https://proxy.example.com/okp"
    )


@pytest.mark.parametrize(
    "bad_value",
    [
        pytest.param("docs.example.com", id="no_scheme"),
        pytest.param("ftp://docs.example.com", id="non_http_scheme"),
        pytest.param("https://", id="no_host"),
        pytest.param("https://docs.example.com/?a=1", id="query_string"),
        pytest.param("https://docs.example.com/#top", id="fragment"),
    ],
)
def test_doc_base_url_rejects_unusable_values(bad_value):
    """A value no client could open as a link base fails at startup, not in every response."""
    with pytest.raises(ValidationError, match="doc_base_url"):
        ServerConfig(doc_base_url=bad_value)
