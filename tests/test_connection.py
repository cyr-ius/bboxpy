"""Tests connection."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import json
import logging
import ssl
import traceback
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession, TCPConnector, web
from aiohttp.test_utils import TestServer
import pytest

from bboxpy import AuthorizationError, Bbox, ServiceNotFoundError, TimeoutExceededError
from bboxpy.auth import BboxRequests
from bboxpy.exceptions import BboxException

from . import load_fixture, mock_error, mock_error_auth, mock_factory, mock_json

TOKEN = {
    "token": "test_token",
    "expires": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
}
OLD_TOKEN = {
    "token": "test_token",
    "expires": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
}


@pytest.fixture
def bbox_instance():
    return load_fixture("device.json").encode("utf-8")


@pytest.mark.asyncio
async def test_async_auth_success() -> None:
    """Test connect."""
    with patch("aiohttp.ClientSession.request", new_callable=mock_json) as mock:
        bbox = Bbox(password="password")
        await bbox.async_login()

    assert len(mock.mock_calls) == 3
    assert bbox._authenticated is True


@pytest.mark.asyncio
async def test_async_auth_no_password() -> None:
    """Test connect."""
    with (
        patch("aiohttp.ClientSession.request", new_callable=mock_json) as mock,
        pytest.raises(RuntimeError, match="No password provided!"),
    ):
        bbox = Bbox(password=None)
        await bbox.async_login()

    assert len(mock.mock_calls) == 0
    assert bbox._authenticated is False


@pytest.mark.asyncio
async def test_async_request_success() -> None:
    """Test connect."""
    with (
        patch("aiohttp.ClientSession.request", new_callable=mock_json) as mock,
        patch("bboxpy.auth.BboxRequests.async_get_token", return_value=TOKEN["token"]),
    ):
        bbox = Bbox(password="password")
        response = await bbox.async_request("test_path")

    assert len(mock.mock_calls) == 3
    assert bbox._authenticated is False
    assert response["raw"] == "raw content"


@pytest.mark.asyncio
async def test_async_request_timeout():
    with (
        patch("aiohttp.ClientSession.request", side_effect=asyncio.TimeoutError),
        pytest.raises(
            TimeoutExceededError, match="Timeout occurred while connecting to Bbox"
        ),
    ):
        bbox = Bbox(password="password")
        await bbox.async_request("test_path")


@pytest.mark.asyncio
async def test_async_login_timeout():
    with (
        patch("aiohttp.ClientSession.request", side_effect=asyncio.TimeoutError),
        pytest.raises(
            AuthorizationError, match="Timeout occurred while connecting to Bbox."
        ),
    ):
        bbox = Bbox(password="password")
        await bbox.async_login()


@pytest.mark.asyncio
async def test_async_request_authorization_error():
    with (
        patch("aiohttp.ClientSession.request", new_callable=mock_error_auth),
        patch("bboxpy.auth.BboxRequests.async_get_token", return_value=TOKEN["token"]),
        pytest.raises(AuthorizationError, match=r"Authorization failed \(401\)"),
    ):
        bbox = Bbox(password="password")
        await bbox.async_request("test_path")


@pytest.mark.asyncio
async def test_async_request_raise_for_status():
    with (
        patch("aiohttp.ClientSession.request", new_callable=mock_error),
        patch("bboxpy.auth.BboxRequests.async_get_token", return_value=TOKEN["token"]),
        pytest.raises(ServiceNotFoundError),
    ):
        bbox = Bbox(password="test_password")
        await bbox.async_request("test_path")


@pytest.mark.asyncio
async def test_async_get_token_success() -> None:
    with (
        patch(
            "bboxpy.auth.BboxRequests.async_auth", new_callable=AsyncMock
        ) as mock_auth,
        patch(
            "bboxpy.auth.BboxRequests.async_request", new_callable=AsyncMock
        ) as mock_request,
    ):
        mock_request.return_value = [{"device": TOKEN}]

        bbox_requests = BboxRequests("password")
        token = await bbox_requests.async_get_token()
        assert token == "test_token"
        mock_auth.assert_called_once()
        mock_request.assert_called_once_with("device/token")


@pytest.mark.asyncio
async def test_async_get_device_info(bbox_instance) -> None:
    with (
        patch("bboxpy.auth.BboxRequests.async_get_token", return_value=TOKEN["token"]),
        patch("aiohttp.ClientSession.request", new_callable=mock_json) as mock_request,
    ):
        mock_request.return_value.read.return_value = bbox_instance
        bbox = Bbox(password="test_password")
        response = await bbox.device.async_get_bbox_summary()

        assert response == json.loads(bbox_instance)
        mock_request.assert_called_once_with(
            "get",
            "https://mabbox.bytel.fr/api/v1/device/summary",
            params={"btoken": "test_token"},
        )


@pytest.mark.asyncio
async def test_async_request_retry():
    with (
        patch("aiohttp.ClientSession.request", new_callable=mock_error) as mock,
        patch("bboxpy.auth.BboxRequests.async_get_token", return_value=TOKEN["token"]),
    ):
        mock.return_value.json.return_value = {
            "exception": {"errors": [{"reason": "Cannot extract request parameters"}]}
        }
        bbox = Bbox(password="test_password")
        with pytest.raises(TimeoutExceededError):
            await bbox.async_request("test_path")


@pytest.mark.asyncio
async def test_session_keeps_cookie_for_ip_host() -> None:
    """Test the authentication cookie is kept when the host is an IP address."""

    async def login(_request: web.Request) -> web.Response:
        response = web.json_response({})
        response.set_cookie("BBOXAUTH", "token")
        return response

    async def check(request: web.Request) -> web.Response:
        return web.json_response({"cookie": request.cookies.get("BBOXAUTH")})

    app = web.Application()
    app.router.add_post("/login", login)
    app.router.add_get("/check", check)

    async with TestServer(app, host="127.0.0.1") as server:
        bbox = Bbox(password="password")
        try:
            base = f"http://127.0.0.1:{server.port}"
            await bbox._session.post(f"{base}/login")
            response = await bbox._session.get(f"{base}/check")
            assert (await response.json())["cookie"] == "token"
        finally:
            await bbox.async_close()


@pytest.mark.asyncio
async def test_async_request_does_not_log_secrets(caplog) -> None:
    """Test the bodies of requests and responses are never logged."""
    caplog.set_level(logging.DEBUG, logger="bboxpy")
    device = {"token": "secret_btoken", "expires": TOKEN["expires"]}
    responses = [
        mock_factory(resp_data={}).return_value,
        mock_factory(resp_data=[{"device": device}]).return_value,
        mock_factory(resp_data={"passphrase": "secret_wifi"}).return_value,
    ]
    with patch(
        "aiohttp.ClientSession.request", new_callable=AsyncMock, side_effect=responses
    ):
        async with Bbox(password="secret_password") as bbox:
            result = await bbox.async_request(
                "wireless", "put", json={"key": "secret_json"}
            )

    assert result == {"passphrase": "secret_wifi"}
    assert "api/v1/wireless" in caplog.text
    assert "secret_" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("factory", [mock_json, mock_error])
async def test_async_logout_resets_authentication(factory) -> None:
    """Test the token is forgotten, even when the logout request fails."""
    async with Bbox(password="password") as bbox:
        bbox._authenticated = True
        bbox._btoken = {
            "token": "test_token",
            "expires": datetime.now(UTC) + timedelta(hours=1),
        }
        with patch("aiohttp.ClientSession.request", new_callable=factory):
            if factory is mock_error:
                with pytest.raises(ServiceNotFoundError):
                    await bbox.async_logout()
            else:
                await bbox.async_logout()

        assert bbox._authenticated is False
        assert bbox._btoken is None


@pytest.mark.asyncio
async def test_unauthorized_resets_authentication() -> None:
    """Test a 401 response triggers a new authentication on the next request."""
    async with Bbox(password="password") as bbox:
        bbox._authenticated = True
        bbox._btoken = {
            "token": "test_token",
            "expires": datetime.now(UTC) + timedelta(hours=1),
        }
        with (
            patch("aiohttp.ClientSession.request", new_callable=mock_error_auth),
            pytest.raises(AuthorizationError),
        ):
            await bbox.async_request("test_path")

        assert bbox._authenticated is False
        assert bbox._btoken is None


@pytest.mark.asyncio
async def test_async_request_propagates_cancellation() -> None:
    """Test the cancellation of a task is not converted to a timeout."""
    started = asyncio.Event()

    async def hang(*_args, **_kwargs):
        started.set()
        await asyncio.Event().wait()

    async with Bbox(password="password") as bbox:
        with patch("aiohttp.ClientSession.request", side_effect=hang):
            task = asyncio.create_task(bbox.async_login())
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert task.cancelled()


@pytest.mark.asyncio
@pytest.mark.parametrize("verify_ssl", [None, True, False])
async def test_verify_ssl_with_provided_session(verify_ssl) -> None:
    """Test an explicit verify_ssl overrides the TLS setting of the session."""
    async with ClientSession(connector=TCPConnector(ssl=False)) as session:
        bbox = Bbox(password="password", session=session, verify_ssl=verify_ssl)
        with patch("aiohttp.ClientSession.request", new_callable=mock_json) as mock:
            await bbox.async_login()

    kwargs = mock.call_args.kwargs
    if verify_ssl is None:
        assert "ssl" not in kwargs
    elif verify_ssl:
        assert kwargs["ssl"].verify_mode is ssl.CERT_REQUIRED
        assert kwargs["ssl"].check_hostname is True
    else:
        assert kwargs["ssl"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "content_type"),
    [
        (401, "{}", "application/json"),
        (404, "{}", "application/json"),
        (404, "not json", "application/json"),
        (404, "not found", "text/plain"),
        (
            400,
            '{"exception": {"errors": [{"reason": "Cannot extract request parameters"}]}}',
            "application/json",
        ),
    ],
)
async def test_error_traceback_does_not_expose_token(
    status, body, content_type
) -> None:
    """Test the token of the URL is not in the traceback of an HTTP error."""

    async def fail(request: web.Request) -> web.Response:
        assert request.query["btoken"] == "secret_btoken"
        return web.Response(status=status, text=body, content_type=content_type)

    app = web.Application()
    app.router.add_get("/api/v1/test_path", fail)

    async with (
        TestServer(app, host="127.0.0.1") as server,
        Bbox(
            password="password", hostname=f"127.0.0.1:{server.port}", use_tls=False
        ) as bbox,
    ):
        with (
            patch.object(bbox, "async_get_token", return_value="secret_btoken"),
            patch("bboxpy.helpers.asyncio.sleep"),
            pytest.raises(BboxException) as exc_info,
        ):
            await bbox.async_request("test_path")

    assert "secret_btoken" not in "".join(traceback.format_exception(exc_info.value))
