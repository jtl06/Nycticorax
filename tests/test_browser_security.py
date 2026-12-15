from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, AsyncMock, patch

from nycti.browser.client import (
    BrowserClient,
    HostResolver,
    _block_web_socket,
    _BrowserPageData,
    _chromium_launch_args,
)
from nycti.browser.models import BrowserToolDataError

_PUBLIC = {"example.com": ("93.184.216.34",)}
_DUAL_STACK = {"example.com": ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946")}
_PIN_RULE = "--host-resolver-rules=MAP example.com 93.184.216.34, MAP * ~NOTFOUND"

_UNSAFE_URLS = (
    # Non-HTTP schemes, credentials and malformed hosts.
    "file:///etc/passwd",
    "ftp://example.com/file",
    "data:text/plain,secret",
    "javascript:alert(1)",
    "//example.com/path",
    "https://user:password@example.com/private",
    "https://example%00.com/private",
    "https://example.com./private",
    # Local, private, metadata and special IP literals.
    *(
        f"http://{host}/secret"
        for host in (
            "127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254",
            "0.0.0.0", "100.64.0.1", "192.0.2.1", "224.0.0.1", "240.0.0.1",
            "[::1]", "[fc00::1]", "[fe80::1]", "[ff02::1]", "[::]", "[::ffff:127.0.0.1]",
            # Alternate numeric loopback forms.
            "2130706433", "0x7f000001", "017700000001", "127.1", "127.0.1", "0x7f.1",
            "%31%32%37.0.0.1",
        )
    ),
)


class BrowserURLSecurityTests(unittest.IsolatedAsyncioTestCase):
    def _client(self, resolver: HostResolver | None = None) -> BrowserClient:
        return BrowserClient(
            enabled=True,
            timeout_seconds=5,
            headless=True,
            allow_headed=False,
            resolve_hostname=resolver or _resolver(_PUBLIC),
        )

    async def test_allows_public_http_and_https_destinations(self) -> None:
        resolver = _RecordingResolver(_DUAL_STACK)
        client = self._client(resolver)

        self.assertEqual(
            "https://example.com/report",
            await client._validate_public_url("https://example.com/report"),
        )
        self.assertEqual(
            "http://93.184.216.34/data",
            await client._validate_public_url("http://93.184.216.34/data"),
        )
        self.assertEqual(["example.com"], resolver.hostnames)

    async def test_rejects_unsafe_schemes_credentials_and_ip_literals(self) -> None:
        for value in _UNSAFE_URLS:
            with self.subTest(value=value), self.assertRaises(BrowserToolDataError):
                await self._client()._validate_public_url(value)

    async def test_rejects_unsafe_dns_hosts(self) -> None:
        records = {
            "localhost.test": ("127.0.0.1",),
            "metadata.google.internal": ("169.254.169.254",),
            "mixed.example": ("93.184.216.34", "10.0.0.4"),
        }
        for host in records:
            with self.subTest(host=host), self.assertRaises(BrowserToolDataError):
                await self._client(_resolver(records))._validate_public_url(f"https://{host}/")

        with self.subTest(host="localhost (never resolved)"):
            resolver = AsyncMock(return_value=("93.184.216.34",))
            with self.assertRaises(BrowserToolDataError):
                await self._client(resolver)._validate_public_url("http://localhost/admin")
            resolver.assert_not_awaited()

    async def test_extract_validates_request_and_final_redirect_destination(self) -> None:
        cases = (
            # name, requested URL, navigated final URL (None: navigation must not run)
            ("private redirect", "https://example.com/start", "http://169.254.169.254/latest/meta-data/"),
            ("private request", "http://127.0.0.1/admin", None),
            ("cross-host public redirect", "https://example.com/start", "https://www.example.com/final"),
        )
        for name, requested, final_url in cases:
            with self.subTest(name):
                client = self._client()
                navigation = AsyncMock(return_value=_BrowserPageData(
                    final_url=final_url or "", title="t", extracted_text="secret",
                ))
                with patch.object(client, "_navigate", navigation):
                    with self.assertRaises(BrowserToolDataError):
                        await client.extract(url=requested)
                if final_url is None:
                    navigation.assert_not_awaited()
                else:
                    navigation.assert_awaited_once()

    async def test_extract_preserves_normal_public_redirect_behavior(self) -> None:
        client = self._client()
        navigation = AsyncMock(return_value=_BrowserPageData(
            final_url="https://example.com/final",
            title=" Example  Report ",
            extracted_text=" Public  report content. ",
        ))

        with patch.object(client, "_navigate", navigation):
            result = await client.extract(url="https://example.com/start")

        self.assertEqual("https://example.com/start", result.requested_url)
        self.assertEqual("https://example.com/final", result.final_url)
        self.assertEqual("Example Report", result.title)
        self.assertEqual("Public report content.", result.content)

    async def test_request_guards(self) -> None:
        metadata = "http://169.254.169.254/latest/meta-data/"
        cases = (
            # name, guard, url, is_navigation, blocked
            ("navigation to private redirect", "_guard_navigation_request", metadata, True, True),
            ("private non-navigation request", "_guard_outbound_request", metadata, False, True),
            ("same-host resource", "_guard_outbound_request", "https://example.com/app.js", None, False),
            ("cross-host resource", "_guard_outbound_request", "https://cdn.example.net/app.js", None, True),
        )
        for name, guard, url, is_navigation, blocked in cases:
            with self.subTest(name):
                client = self._client()
                route = SimpleNamespace(abort=AsyncMock(), continue_=AsyncMock())
                request = SimpleNamespace(url=url)
                if is_navigation is not None:
                    request.is_navigation_request = lambda value=is_navigation: value
                kwargs = {"allowed_hostname": "example.com"} if guard == "_guard_outbound_request" else {}

                result = await getattr(client, guard)(route, request, **kwargs)

                if blocked:
                    self.assertIsInstance(result, BrowserToolDataError)
                    route.abort.assert_awaited_once_with("blockedbyclient")
                    route.continue_.assert_not_awaited()
                else:
                    self.assertIsNone(result)
                    route.continue_.assert_awaited_once()
                    route.abort.assert_not_awaited()

    async def test_chromium_launch_pins_dns_and_installs_request_guards(self) -> None:
        dual_stack = await self._client(_resolver(_DUAL_STACK))._validate_public_destination(
            "https://example.com/report"
        )
        pinned_args = _chromium_launch_args(dual_stack)
        self.assertIn("--no-proxy-server", pinned_args)
        self.assertIn("--force-webrtc-ip-handling-policy=disable_non_proxied_udp", pinned_args)

        client = self._client()
        destination = await client._validate_public_destination("https://example.com/report")
        page = SimpleNamespace(
            url="https://example.com/final",
            goto=AsyncMock(),
            wait_for_load_state=AsyncMock(),
            title=AsyncMock(return_value="Example"),
            evaluate=AsyncMock(return_value="Content"),
        )
        context = SimpleNamespace(
            route=AsyncMock(),
            route_web_socket=AsyncMock(),
            new_page=AsyncMock(return_value=page),
            close=AsyncMock(),
        )
        browser = SimpleNamespace(new_context=AsyncMock(return_value=context), close=AsyncMock())
        launch = AsyncMock(return_value=browser)
        playwright = SimpleNamespace(chromium=SimpleNamespace(launch=launch))

        with patch(
            "playwright.async_api.async_playwright",
            return_value=_AsyncContextManager(playwright),
        ):
            result = await client._navigate(destination, launch_headless=True, timeout_ms=5000)

        launch_call = launch.await_args
        assert launch_call is not None
        self.assertIn(_PIN_RULE, launch_call.kwargs["args"])
        browser.new_context.assert_awaited_once_with(user_agent=ANY, service_workers="block")
        context.route.assert_awaited_once()
        context.route_web_socket.assert_awaited_once()
        self.assertEqual("https://example.com/final", result.final_url)

    async def test_web_sockets_are_blocked(self) -> None:
        route = SimpleNamespace(close=AsyncMock())

        await _block_web_socket(route)

        route.close.assert_awaited_once_with(
            code=1008,
            reason="Browser extraction blocks WebSocket connections.",
        )


class _RecordingResolver:
    def __init__(self, records: dict[str, Sequence[str]]) -> None:
        self.records = records
        self.hostnames: list[str] = []

    async def __call__(self, hostname: str) -> Sequence[str]:
        self.hostnames.append(hostname)
        return self.records[hostname]


class _AsyncContextManager:
    def __init__(self, value: object) -> None:
        self.value = value

    async def __aenter__(self) -> object:
        return self.value

    async def __aexit__(self, *_args: object) -> None:
        return None


def _resolver(records: dict[str, Sequence[str]]) -> HostResolver:
    async def resolve(hostname: str) -> Sequence[str]:
        return records[hostname]

    return resolve
