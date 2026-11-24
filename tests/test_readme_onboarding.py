"""The README is also the PyPI page: guard the onboarding facts it states.

Each check pins a statement that was wrong on the page:

* there was no way to learn how to get a key;
* the Install section told users to point ``POLYSIM_BASE_URL`` at staging,
  where a production key is rejected (staging has its own database);
* the rate-limit table called the free tier read-only with no balance, which
  stopped being true for keys issued from 2026-09-05;
* the PyPI "API Reference" link pointed at ``api.polysimulator.com/docs``,
  which answers 404.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")


def _section(heading: str) -> str:
    start = README.index(heading)
    nxt = README.find("\n## ", start + len(heading))
    return README[start : nxt if nxt != -1 else len(README)]


def test_readme_explains_how_to_get_an_api_key():
    section = _section("## Get an API key")
    # The key page moved from /api-keys to the developer console; the SDK's own
    # ApiKeyRequiredError message points there too.
    assert "polysimulator.com/console" in section
    assert "bootstrap(" in section, "the headless first-key path must be shown"


def test_no_instruction_points_the_sdk_at_staging():
    sources = [ROOT / "README.md", *sorted((ROOT / "scripts").glob("0*.py"))]
    sources += sorted((ROOT / "polysim_sdk").glob("*.py"))
    offenders = [
        f"{path.relative_to(ROOT)}:{n}"
        for path in sources
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if "staging-api.polysimulator.com" in line
    ]
    assert offenders == []


def test_free_row_says_free_keys_can_trade():
    table = _section("## Rate limits")
    free_row = next(line for line in table.splitlines() if line.startswith("| Free |"))
    cells = [c.strip() for c in free_row.strip("|").split("|")]
    assert cells[1:5] == ["2", "120", "1", "1"], "rps / rpm / WS / batch"
    assert "read only" not in free_row
    assert "$100" in free_row
    assert "100 orders" in table
    assert "2026-09-05" in table


def test_pypi_api_reference_link_is_not_the_dead_docs_url():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^"API Reference" = "([^"]+)"', pyproject, re.MULTILINE)
    assert match, "project.urls must keep an API Reference link"
    url = match.group(1)
    assert url != "https://api.polysimulator.com/docs"
    assert url.startswith("https://docs.polysimulator.com/")
