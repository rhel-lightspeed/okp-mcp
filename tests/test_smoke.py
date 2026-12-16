"""Tests for the MCP server entry point and transport dispatch."""

import logging

from importlib.metadata import version

import pytest

from pydantic import SecretStr

import okp_mcp

from okp_mcp import __version__
from okp_mcp import mcp
from okp_mcp.__main__ import _configure_logging
from okp_mcp.__main__ import main
from okp_mcp.config import ServerConfig
from okp_mcp.config import Transport
from okp_mcp.metrics import PrometheusMiddleware
from okp_mcp.request_id import RequestIDHeaderMiddleware


@pytest.fixture
def _mock_mcp_run(mocker):
    """Patch mcp.run for the duration of a test."""
    return mocker.patch("okp_mcp.__main__.mcp")


def _assert_http_run(mock_mcp, transport: str, host: str, port: int) -> None:
    """HTTP transports include Prometheus and request ID response middleware."""
    mock_mcp.run.assert_called_once()
    _, kwargs = mock_mcp.run.call_args

    assert kwargs["transport"] == transport
    assert kwargs["host"] == host
    assert kwargs["port"] == port
    assert len(kwargs["middleware"]) == 2
    middleware_classes = [m.cls for m in kwargs["middleware"]]
    assert middleware_classes[0] is PrometheusMiddleware
    assert middleware_classes[1] is RequestIDHeaderMiddleware


def test_version_is_available_from_package_metadata():
    """Package version comes from installed distribution metadata."""
    assert __version__ == version("okp-mcp")


def test_mcp_object_exists():
    """Package exposes a non-None mcp instance."""
    assert mcp is not None


def test_public_api():
    """__all__ advertises the expected public symbols."""
    assert okp_mcp.__all__ == ["mcp"]


def test_main_prints_version_without_starting_server(_mock_mcp_run, capsys, mocker):
    """Version mode prints package metadata and exits before server startup."""
    mocker.patch("okp_mcp.__main__.CONFIG", ServerConfig(version=True))

    with pytest.raises(SystemExit):
        main()

    assert capsys.readouterr().out == f"{version('okp-mcp')}\n"
    _mock_mcp_run.run.assert_not_called()


def test_main_defaults_to_streamable_http(_mock_mcp_run, mocker):
    """Default transport is streamable-http when no args or env vars are set."""
    config = ServerConfig()

    mocker.patch("okp_mcp.__main__.CONFIG", config)
    main()

    _assert_http_run(_mock_mcp_run, transport=Transport.streamable_http, host="0.0.0.0", port=8000)


def test_main_initializes_error_reporting(_mock_mcp_run, mocker):
    """Configured GlitchTip setup runs before the server starts."""
    config = ServerConfig(glitchtip_dsn=SecretStr("https://glitchtip.example.com/1"))
    call_order: list[str] = []

    mocker.patch("okp_mcp.__main__.CONFIG", config)
    mock_init = mocker.patch("okp_mcp.__main__.initialize_error_reporting")
    mock_init.side_effect = lambda _cfg: call_order.append("init")
    _mock_mcp_run.run.side_effect = lambda *args, **kwargs: call_order.append("run")
    main()

    mock_init.assert_called_once_with(config)
    glitchtip_dsn = mock_init.call_args.args[0].glitchtip_dsn
    assert glitchtip_dsn is not None
    assert glitchtip_dsn.get_secret_value() == "https://glitchtip.example.com/1"
    assert call_order == ["init", "run"]
    _assert_http_run(_mock_mcp_run, transport=Transport.streamable_http, host="0.0.0.0", port=8000)


def test_main_stdio_transport(_mock_mcp_run, mocker):
    """stdio transport calls mcp.run without host/port."""
    config = ServerConfig(transport=Transport.stdio)

    mocker.patch("okp_mcp.__main__.CONFIG", config)
    main()

    _mock_mcp_run.run.assert_called_once_with(transport=Transport.stdio, show_banner=False)


@pytest.mark.parametrize("transport", [Transport.sse, Transport.streamable_http])
def test_main_http_transports(_mock_mcp_run, mocker, transport):
    """SSE and streamable-http transports pass host and port to mcp.run."""
    config = ServerConfig(transport=transport)

    mocker.patch("okp_mcp.__main__.CONFIG", config)
    main()

    _assert_http_run(_mock_mcp_run, transport=transport, host="0.0.0.0", port=8000)


def test_main_custom_host_and_port(_mock_mcp_run, mocker):
    """Custom host and port are forwarded to mcp.run."""
    config = ServerConfig(transport=Transport.sse, host="127.0.0.1", port=3000)

    mocker.patch("okp_mcp.__main__.CONFIG", config)
    main()

    _assert_http_run(_mock_mcp_run, transport=Transport.sse, host="127.0.0.1", port=3000)


def test_main_env_var_transport(_mock_mcp_run, mocker):
    """MCP_TRANSPORT env var selects the transport when no CLI arg is given."""
    mocker.patch.dict("os.environ", {"MCP_TRANSPORT": "sse"})
    config = ServerConfig()

    mocker.patch("okp_mcp.__main__.CONFIG", config)
    main()

    _assert_http_run(_mock_mcp_run, transport=Transport.sse, host="0.0.0.0", port=8000)


def test_main_cli_overrides_env_var(_mock_mcp_run, mocker):
    """CLI arguments take precedence over environment variables."""
    mocker.patch.dict("os.environ", {"MCP_TRANSPORT": "sse", "MCP_PORT": "7777"})
    config = ServerConfig()

    mocker.patch("okp_mcp.__main__.CONFIG", config)
    main()

    _assert_http_run(_mock_mcp_run, transport=Transport.sse, host="0.0.0.0", port=7777)


def test_configure_logging_silences_httpx(mocker):
    """httpx logs every request at INFO with the full URL.

    The HTML mirror URL can carry credentials and names an internal host, and
    okp_mcp.outline is careful never to log it -- which only holds because
    httpx itself is quietened here.
    """
    httpx_logger = logging.getLogger("httpx")
    previous = httpx_logger.level
    httpx_logger.setLevel(logging.NOTSET)
    try:
        mocker.patch("logging.basicConfig")
        _configure_logging("DEBUG")
        assert httpx_logger.level == logging.WARNING
    finally:
        httpx_logger.setLevel(previous)
