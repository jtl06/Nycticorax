"""Keep the offline suite independent of credentials and provider availability."""
import socket

import pytest


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_network(*args, **kwargs):
        # A pytest failure is not a normal provider exception the agent can swallow.
        pytest.fail("Unexpected network access in offline test. Inject a fake transport or resolver.")

    monkeypatch.setattr(socket, "getaddrinfo", unexpected_network)
    monkeypatch.setattr(socket.socket, "connect", unexpected_network)
    monkeypatch.setattr(socket.socket, "connect_ex", unexpected_network)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
