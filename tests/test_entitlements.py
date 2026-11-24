"""``entitlements()`` cannot work with an API key, and says so.

``GET /v1/account/me/entitlements`` is authenticated by a signed-in web
session only (``Depends(get_web_user_lazy)`` in the backend: a Bearer JWT,
never ``X-API-Key``), and the backend has no API-key equivalent. The method
used to send the request anyway and surface a bare ``401`` that read like a
bad key. It now raises a :class:`PolySimError` that names the reason and the
calls that do work, without a network round trip.

No respx route is registered: if the method still made the request, respx
would fail the test with an unmocked-request error.
"""

from __future__ import annotations

import pytest

from polysim_sdk.exceptions import ApiError, PolySimError


def _assert_explains(exc: PolySimError) -> None:
    assert not isinstance(exc, ApiError), "no request is made, so there is no HTTP status"
    text = str(exc)
    assert "/v1/account/me/entitlements" in text
    assert "JWT" in text
    assert "me()" in text and "tiers()" in text


def test_sync_entitlements_raises_a_clear_error_without_a_request(client, respx_mock):
    with pytest.raises(PolySimError) as ei:
        client.entitlements()
    _assert_explains(ei.value)
    assert respx_mock.calls.call_count == 0


async def test_async_entitlements_raises_a_clear_error_without_a_request(aclient, respx_mock):
    with pytest.raises(PolySimError) as ei:
        await aclient.entitlements()
    _assert_explains(ei.value)
    assert respx_mock.calls.call_count == 0


def test_the_readme_generic_handler_works_for_this_error(client, respx_mock):
    """README: ``except PolySimError as exc: print(exc.status_code)``. An error
    raised without a request must carry the attribute (None), not raise
    AttributeError inside the caller's handler (Codex on #5232)."""
    try:
        client.entitlements()
    except PolySimError as exc:
        line = f"other API error ({exc.status_code}): {exc}"
    assert line.startswith("other API error (None): ")
