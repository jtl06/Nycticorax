"""Shared HTTP and payload decoding for market data providers."""
from __future__ import annotations

import gzip
import json
from collections.abc import Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.request import Request

from nycti.http_tls import urlopen

HttpErrorFactory = Callable[[int | None, str], Exception]


def read_url(url: str, headers: Mapping[str, str], *, timeout: float, label: str,
             http_error: HttpErrorFactory, data_error: type[Exception], gzip_ok: bool = False) -> str:
    """Shared provider GET: typed transport errors, optional gzip, strict text decoding."""
    try:
        with urlopen(Request(url, method="GET", headers=dict(headers)), timeout=timeout) as response:
            raw = response.read()
            encoding = response.headers.get("Content-Encoding", "") if gzip_ok else ""
            charset = response.headers.get_content_charset() or "utf-8"
    except HTTPError as exc:
        raise http_error(exc.code, exc.read().decode("utf-8", errors="replace").strip()) from exc
    except URLError as exc:
        raise http_error(None, f"{label} request failed: {getattr(exc, 'reason', exc)}.") from exc
    if not raw:
        raise data_error(f"{label} response was empty.")
    if encoding.casefold() == "gzip":
        raw = gzip.decompress(raw)
    try:
        return raw.decode(charset)
    except UnicodeDecodeError as exc:
        raise data_error(f"{label} response was not valid text.") from exc


def read_json(url: str, headers: Mapping[str, str], *, label: str, data_error: type[Exception], **kwargs) -> object:
    text = read_url(url, headers, label=label, data_error=data_error, **kwargs)
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise data_error(f"{label} response was not valid JSON.") from exc


# Shared provider-payload normalization for Twelve Data and Yahoo responses.
def require_symbol(symbol: str, error: type[Exception]) -> str:
    normalized = symbol.strip().upper()
    if not normalized:
        raise error("Symbol cannot be empty.")
    return normalized


def clean_text(value: object) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def coerce_float(value: object) -> float | None:
    value = value.get("raw") if isinstance(value, Mapping) else value
    try:
        return float(value) if isinstance(value, (int, float, str)) else None
    except ValueError:
        return None


def coerce_int(value: object) -> int | None:
    value = value.get("raw") if isinstance(value, Mapping) else value
    if isinstance(value, int) or (isinstance(value, float) and value.is_integer()):
        return int(value)
    try:
        return int(float(value)) if isinstance(value, str) else None
    except ValueError:
        return None
