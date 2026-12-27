"""Where the model's address and key come from. First match wins, as a whole:

1. what the user entered on the page's Settings panel (kept in memory, gone when the server stops);
2. environment variables, or a .env in this project (see .env.example);
3. the .env of the agent-sdk checkout next door.

A hosted studio uses none of these: each visitor sends their own with each request, and it is never stored.
"""

from __future__ import annotations

import ipaddress
import os
import socket
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from agentsdk.config import DEFAULT_MODEL
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent


class SettingsError(ValueError):
    """Settings the user must correct; the message is shown to them."""


@dataclass(frozen=True)
class ModelSettings:
    base_url: str
    api_key: str = field(repr=False)
    model: str
    source: str

    def public(self) -> dict:
        """What the page may see: never the key."""
        return {"configured": True, "base_url": self.base_url, "host": urlsplit(self.base_url).hostname,
                "model": self.model, "source": self.source}


_entered: ModelSettings | None = None


def clean_url(url: str) -> str:
    url = url.strip().rstrip("/")
    url = url.removesuffix("/v1")  # the client adds /v1 itself
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SettingsError("The API address must start with https:// (or http:// for a local server).")
    return url


def current() -> ModelSettings | None:
    if _entered is not None:
        return _entered
    for values, source in (
        (os.environ, "environment variables"),
        (dotenv_values(ROOT / ".env"), ".env in this project"),
        (dotenv_values(ROOT.parent / "agent-sdk" / ".env"), ".env in the agent-sdk folder"),
    ):
        url, key = (values.get("BASE_URL") or "").strip(), (values.get("MODEL_API_KEY") or "").strip()
        if url and key:
            return ModelSettings(clean_url(url), key, (values.get("DEFAULT_MODEL") or "").strip() or DEFAULT_MODEL, source)
    return None


def enter(base_url: str, api_key: str, model: str) -> ModelSettings:
    global _entered
    url, key, known, source = clean_url(base_url), api_key.strip(), current(), "entered on this page"
    if not key:
        # A stored key is only ever sent to the address it was stored with.
        if known is None or known.base_url != url:
            raise SettingsError("Enter the API key for this address.")
        key, source = known.api_key, known.source
    if not model.strip():
        raise SettingsError("Enter a model name.")
    _entered = ModelSettings(url, key, model.strip(), source)
    return _entered


def visitor(base_url: str, api_key: str, model: str) -> ModelSettings:
    """A visitor's own model, for one request. It looks up the address, so call it in a thread."""
    url, key, name = clean_url(base_url), api_key.strip(), model.strip()
    if not key or not name:
        raise SettingsError("Enter your own API key and a model name in Settings.")
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise SettingsError("The API address must start with https://.")
    # The server calls this address, so it must not lead into the network the server is in.
    try:
        found = {ipaddress.ip_address(row[4][0]) for row in socket.getaddrinfo(parts.hostname, parts.port or 443)}
    except (OSError, ValueError):
        raise SettingsError("The API address could not be found.") from None
    if not all((getattr(ip, "ipv4_mapped", None) or ip).is_global for ip in found):
        raise SettingsError("The API address must be on the public internet.")
    return ModelSettings(url, key, name, "this browser tab")


def suggested() -> dict:
    """What a hosted studio's Settings panel starts with: an address and a model, never a key."""
    return {"base_url": os.environ.get("BASE_URL", "").strip(), "model": os.environ.get("DEFAULT_MODEL", "").strip()}


def forget() -> None:
    global _entered
    _entered = None
