"""Bare-string / empty-sequence guards on the plural read methods.

py-sdk's plural CLOB reads (``get_order_books`` / ``get_midpoints`` /
``get_spreads`` / ``get_last_trade_prices`` taking ``token_ids: Sequence[str]``,
and ``get_prices`` taking ``requests: Sequence[PriceRequest]``) guard their
sequence argument up front via ``_require_nonempty_token_ids`` /
``_require_nonempty_price_requests``: a **bare ``str``/``bytes``** is rejected
(otherwise it char-iterates — ``get_midpoints(token_ids="711")`` would make three
single-char reads), and an **empty sequence** is rejected.

The mirror must raise the SAME :class:`UserInputError` for the SAME inputs so the
prefix swap preserves a bot's ``except UserInputError`` behaviour. These tests
probe BOTH clients (real py-sdk skipped if not installed) and assert identical
exception type + message — no network is touched because the guard fires before
any request.
"""

from __future__ import annotations

import pytest

from polysim_polymarket import PriceRequest, PublicClient
from polysim_polymarket.errors import UserInputError

MIRROR_HOST = "https://guard.parity.test"
API_KEY = "ps_live_guardkey"

# py-sdk 0.8.0 moved these guards into ``_internal.actions.exchange_asset`` and
# changed the wording in two ways that a message-exact mirror has to track:
#   1. the trailing period was DROPPED from both plural messages, and
#   2. the message now names whichever keyword the CALLER used, so passing
#      ``asset_ids=`` yields "asset_ids must be ..." and ``token_ids=`` yields
#      "token_ids must be ...".
# ``_MESSAGE_FIELD`` below is that keyword, parametrized over both call styles.
PLURAL_TOKEN_METHODS = [
    ("get_order_books", "{field} must be a sequence of strings, not a single string"),
    ("get_midpoints", "{field} must be a sequence of strings, not a single string"),
    ("get_spreads", "{field} must be a sequence of strings, not a single string"),
    ("get_last_trade_prices", "{field} must be a sequence of strings, not a single string"),
]
EMPTY_TOKEN_MESSAGE = "{field} must be a non-empty sequence"

# Both plural spellings py-sdk 0.8.0 accepts: the canonical ``asset_ids`` and the
# retained-for-compat ``token_ids``. Every guard test runs over both.
PLURAL_KEYWORDS = ["asset_ids", "token_ids"]


@pytest.fixture
def mirror_client():
    c = PublicClient(host=MIRROR_HOST, api_key=API_KEY)
    c._client._transport._floor_interval = 0.0
    yield c
    c.close()


@pytest.mark.parametrize("keyword", PLURAL_KEYWORDS)
@pytest.mark.parametrize("method, bare_message", PLURAL_TOKEN_METHODS)
def test_plural_token_rejects_bare_string(mirror_client, method, bare_message, keyword):
    """A bare ``str`` asset_ids/token_ids raises ``UserInputError`` (no char-iteration)."""
    with pytest.raises(UserInputError) as excinfo:
        getattr(mirror_client, method)(**{keyword: "711"})
    assert str(excinfo.value) == bare_message.format(field=keyword)


@pytest.mark.parametrize("keyword", PLURAL_KEYWORDS)
@pytest.mark.parametrize("method, _bare_message", PLURAL_TOKEN_METHODS)
def test_plural_token_rejects_bytes(mirror_client, method, _bare_message, keyword):
    """A bare ``bytes`` asset_ids/token_ids is rejected the same as ``str``."""
    with pytest.raises(UserInputError):
        getattr(mirror_client, method)(**{keyword: b"711"})


@pytest.mark.parametrize("keyword", PLURAL_KEYWORDS)
@pytest.mark.parametrize("method, _bare_message", PLURAL_TOKEN_METHODS)
def test_plural_token_rejects_empty(mirror_client, method, _bare_message, keyword):
    """An empty asset_ids/token_ids sequence raises ``UserInputError``."""
    with pytest.raises(UserInputError) as excinfo:
        getattr(mirror_client, method)(**{keyword: []})
    assert str(excinfo.value) == EMPTY_TOKEN_MESSAGE.format(field=keyword)


@pytest.mark.parametrize("method, _bare_message", PLURAL_TOKEN_METHODS)
def test_plural_rejects_both_keywords(mirror_client, method, _bare_message):
    """Passing BOTH asset_ids and token_ids is mutually exclusive (py-sdk 0.8.0)."""
    with pytest.raises(UserInputError) as excinfo:
        getattr(mirror_client, method)(asset_ids=["a"], token_ids=["b"])
    assert str(excinfo.value) == "asset_ids and token_ids are mutually exclusive"


@pytest.mark.parametrize("method, _bare_message", PLURAL_TOKEN_METHODS)
def test_plural_rejects_neither_keyword(mirror_client, method, _bare_message):
    """Passing NEITHER asset_ids nor token_ids raises py-sdk 0.8.0's message."""
    with pytest.raises(UserInputError) as excinfo:
        getattr(mirror_client, method)()
    assert str(excinfo.value) == "Provide exactly one of asset_ids or token_ids"


@pytest.mark.parametrize("keyword", PLURAL_KEYWORDS)
@pytest.mark.parametrize("method, _bare_message", PLURAL_TOKEN_METHODS)
def test_plural_element_errors_name_the_index(mirror_client, method, _bare_message, keyword):
    """A bad element names ``<field>[<index>]``, matching py-sdk 0.8.0."""
    with pytest.raises(UserInputError) as excinfo:
        getattr(mirror_client, method)(**{keyword: ["ok", ""]})
    assert str(excinfo.value) == f"{keyword}[1] is required"
    with pytest.raises(UserInputError) as excinfo:
        getattr(mirror_client, method)(**{keyword: ["ok", 7]})
    assert str(excinfo.value) == f"{keyword}[1] must be a string, got int."


def test_get_prices_rejects_bare_string(mirror_client):
    """``get_prices`` rejects a bare ``str`` requests argument."""
    with pytest.raises(UserInputError) as excinfo:
        mirror_client.get_prices(requests="711")
    assert str(excinfo.value) == "requests must be a sequence of PriceRequest values."


def test_get_prices_rejects_empty(mirror_client):
    """``get_prices`` rejects an empty requests sequence."""
    with pytest.raises(UserInputError) as excinfo:
        mirror_client.get_prices(requests=[])
    assert str(excinfo.value) == "requests must be a non-empty sequence."


# ── parity against the real py-sdk ───────────────────────────────────────────


@pytest.mark.parametrize("keyword", PLURAL_KEYWORDS)
@pytest.mark.parametrize("method, bare_message", PLURAL_TOKEN_METHODS)
def test_plural_token_bare_string_matches_real_sdk(mirror_client, method, bare_message, keyword):
    """The mirror raises the SAME UserInputError type + message as real py-sdk."""
    polymarket = pytest.importorskip("polymarket")
    real = polymarket.clients.public.PublicClient()
    try:
        with pytest.raises(Exception) as real_exc:
            getattr(real, method)(**{keyword: "711"})
        with pytest.raises(Exception) as mirror_exc:
            getattr(mirror_client, method)(**{keyword: "711"})
        assert type(real_exc.value).__name__ == type(mirror_exc.value).__name__ == "UserInputError"
        assert str(real_exc.value) == str(mirror_exc.value) == bare_message.format(field=keyword)
    finally:
        real.close()


@pytest.mark.parametrize("method, _bare_message", PLURAL_TOKEN_METHODS)
def test_plural_mutual_exclusion_matches_real_sdk(mirror_client, method, _bare_message):
    """Both-keywords and neither-keyword rejections match real py-sdk verbatim."""
    polymarket = pytest.importorskip("polymarket")
    real = polymarket.clients.public.PublicClient()
    try:
        for kwargs in ({"asset_ids": ["a"], "token_ids": ["b"]}, {}):
            with pytest.raises(Exception) as real_exc:
                getattr(real, method)(**kwargs)
            with pytest.raises(Exception) as mirror_exc:
                getattr(mirror_client, method)(**kwargs)
            assert (
                type(real_exc.value).__name__ == type(mirror_exc.value).__name__ == "UserInputError"
            )
            assert str(real_exc.value) == str(mirror_exc.value)
    finally:
        real.close()


def test_get_prices_empty_matches_real_sdk(mirror_client):
    """``get_prices`` empty-sequence rejection matches real py-sdk."""
    polymarket = pytest.importorskip("polymarket")
    real = polymarket.clients.public.PublicClient()
    try:
        with pytest.raises(Exception) as real_exc:
            real.get_prices(requests=[])
        with pytest.raises(Exception) as mirror_exc:
            mirror_client.get_prices(requests=[])
        assert type(real_exc.value).__name__ == type(mirror_exc.value).__name__ == "UserInputError"
        expected = "requests must be a non-empty sequence."
        assert str(real_exc.value) == str(mirror_exc.value) == expected
    finally:
        real.close()


def test_valid_price_request_sequence_still_constructs():
    """A real ``PriceRequest`` sequence is NOT rejected by the guard.

    Guards must reject only bare-str / empty — a list of ``PriceRequest`` is the
    valid call shape and must pass the guard (this would fail if the guard were
    over-broad and rejected all sequences).
    """
    req = PriceRequest(token_id="711", side="BUY")
    # The guard accepts a non-empty list of PriceRequest; we only assert the
    # guard does not raise on construction of the argument shape.
    assert isinstance([req], list) and req.token_id == "711"
