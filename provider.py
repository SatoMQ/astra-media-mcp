"""Opt-in external Responses API clients. Import never reads credentials or makes requests."""

from __future__ import annotations

import os

import httpx


def get_client() -> httpx.Client:
    if os.environ.get("ASTRA_ENABLE_REMOTE") != "1":
        raise ValueError("set ASTRA_ENABLE_REMOTE=1 to enable external analysis")
    provider = os.environ.get("ASTRA_PROVIDER", "xingchiapi")
    if provider == "xingchiapi":
        base_url, variable = "https://api.xingchiapi.com/v1/", "XINGCHIAPI_API_KEY"
    elif provider == "openai":
        base_url, variable = "https://api.openai.com/v1/", "OPENAI_API_KEY"
    else:
        raise ValueError("ASTRA_PROVIDER must be xingchiapi or openai")
    key = os.environ.get(variable)
    if not key:
        raise ValueError(f"{variable} is not set")
    return httpx.Client(
        base_url=base_url,
        headers={"Authorization": f"Bearer {key}"},
        timeout=httpx.Timeout(120, connect=10),
        follow_redirects=False,
    )
