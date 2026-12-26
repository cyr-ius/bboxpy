"""Bbox connect."""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
import socket
import ssl
from typing import Any, cast

from aiohttp import (
    ClientError,
    ClientResponseError,
    ClientSession,
    CookieJar,
    TCPConnector,
)

from .exceptions import (
    AuthorizationError,
    HttpRequestError,
    ServiceNotFoundError,
    TemporaryError,
    TimeoutExceededError,
)
from .helpers import retry

_LOGGER = logging.getLogger(__name__)

API_VERSION = "api/v1"
TEMPORARY_ERROR_REASONS = ["Cannot extract request parameters"]
DELAY = 1
TRIES = 3


class BboxRequests:
    """Class request."""

    _authenticated: bool = False
    _btoken: dict[str, Any] | None = None

    def __init__(
        self,
        password: str,
        hostname: str | None = None,
        timeout: int | None = None,
        session: ClientSession | None = None,
        use_tls: bool = True,
        verify_ssl: bool | None = None,
        use_dns_cache: bool = True,
    ) -> None:
        """Initialize.

        verify_ssl: check the TLS certificate of the Bbox. By default, certificates are
        verified, unless a session is provided: its own TLS settings then apply. An
        explicit True or False always takes precedence over the settings of the session.
        """

        self.password = password
        # TLS setting to enforce on each request, None to use the one of the session
        self._request_verify_ssl: bool | None = None
        self._ssl_context: ssl.SSLContext | None = None
        if session is None:
            conn = TCPConnector(
                use_dns_cache=use_dns_cache,
                verify_ssl=verify_ssl is not False,
                family=socket.AF_INET,
            )
            # By default aiohttp drops cookies set by an IP address host, which breaks
            # the authentication cookie when the Bbox is reached by its IP (ex: 192.168.1.254)
            session = ClientSession(connector=conn, cookie_jar=CookieJar(unsafe=True))
        elif use_tls:
            self._request_verify_ssl = verify_ssl
        self._session = session
        self._timeout = timeout or 120
        self._uri = f"http{'s' if use_tls else ''}://{hostname or 'mabbox.bytel.fr'}/{API_VERSION}"

    def _reset_auth(self) -> None:
        """Forget the authentication state and the token."""
        self._authenticated = False
        self._btoken = None

    async def _async_get_request_ssl(self) -> ssl.SSLContext | bool:
        """Return the TLS setting that overrides the one of the provided session."""
        if not self._request_verify_ssl:
            return False
        # aiohttp ignores ssl=True when the connector of the session disables the
        # verification: only an explicit context enforces it.
        if self._ssl_context is None:
            # Loading the certificates blocks: keep it out of the event loop
            self._ssl_context = await asyncio.to_thread(ssl.create_default_context)
        return self._ssl_context

    @retry(exceptions=TemporaryError, tries=TRIES, delay=DELAY, logger=_LOGGER)
    async def async_request(self, path: str, method: str = "get", **kwargs: Any) -> Any:
        """Request url with method."""
        contents = ""
        response = None
        try:
            url = f"{self._uri}/{path}"

            if path not in ["login", "device/token"]:
                token = await self.async_get_token()
                if "params" in kwargs:
                    kwargs["params"].update({"btoken": token})
                else:
                    kwargs["params"] = {"btoken": token}

            if self._request_verify_ssl is not None:
                kwargs["ssl"] = await self._async_get_request_ssl()

            async with asyncio.timeout(self._timeout):
                # Never log the bodies: they contain secrets (token, Wi-Fi passphrases)
                _LOGGER.debug("Request: %s (%s)", url, method)
                response = await self._session.request(method, url, **kwargs)
                contents = (await response.read()).decode("utf8")
                response.raise_for_status()
        except TimeoutError as error:
            raise TimeoutExceededError(
                "Timeout occurred while connecting to Bbox."
            ) from error
        except ClientResponseError:
            # "from None" below: the text of this exception holds the URL with the token
            if response is not None and response.status == 401:
                # Session expired on the Bbox: authenticate again on the next request
                self._reset_auth()
            if response and "application/json" in response.headers.get(
                "Content-Type", ""
            ):
                try:
                    result = await response.json()
                except ValueError:
                    raise ServiceNotFoundError(response.status, contents) from None
                if response.status in [401, 429, 403]:
                    raise AuthorizationError(
                        f"Authorization failed ({response.status})"
                    ) from None
                if (
                    response.status >= 400
                    and isinstance(result, dict)
                    and "exception" in result
                    and isinstance(result["exception"], dict)
                ):
                    for err in result["exception"].get("errors", []):
                        if err.get("reason") in TEMPORARY_ERROR_REASONS:
                            raise TemporaryError(result) from None
                raise ServiceNotFoundError(response.status, result) from None
            raise ServiceNotFoundError(
                response.status if response else "", contents
            ) from None
        except (ClientError, socket.gaierror) as error:
            raise HttpRequestError(
                f"Error occurred while communicating with Bbox router. ({error})"
            ) from error

        result = (
            json.loads(contents)
            if "application/json" in response.headers.get("Content-Type", "")
            else contents
        )
        _LOGGER.debug(
            "Result: %s (%s) - %s characters", url, response.status, len(contents)
        )
        return result

    async def async_auth(self) -> bool:
        """Request authentication."""
        if not self.password:
            raise RuntimeError("No password provided!")
        if self._authenticated:
            return self._authenticated
        await self.async_request(
            "login", "post", data={"password": self.password, "remember": 1}
        )
        self._authenticated = True

        return self._authenticated

    async def async_get_token(self) -> str:
        """Request token."""
        if self._btoken:
            if not self._btoken["expires"] < datetime.now().astimezone():
                _LOGGER.debug(
                    "Previously retrieved Bbox token always valid (expire on %s), use it",
                    self._btoken["expires"],
                )
                return cast(str, self._btoken["token"])
            _LOGGER.debug(
                "Bbox token expired since %s, renewing it", self._btoken["expires"]
            )

        # Ensure we are authenticated
        await self.async_auth()

        result = await self.async_request("device/token")
        self._btoken = {
            "token": result[0]["device"]["token"],
            "expires": datetime.fromisoformat(result[0]["device"]["expires"]),
        }
        return cast(str, self._btoken["token"])
