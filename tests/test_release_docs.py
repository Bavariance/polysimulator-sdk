"""Guard the release facts the CHANGELOG and the release runbook state.

Each check pins a statement that was wrong while 0.7.0 was being prepared:

* the CHANGELOG called 0.7.0 "Published on PyPI" in the tree that is built
  BEFORE the upload, while RELEASING said it was not uploaded yet;
* the README (the PyPI page, frozen per version once uploaded) links the
  changelog on the public mirror, but the runbook uploaded to PyPI before the
  mirror push, so the link 404ed for anyone installing in between;
* the CHANGELOG said split/merge are no-ops on the hosted API without saying
  that only the ``polysim_polymarket`` clients fall back to a no-op: the native
  ``PolySimClient`` / ``AsyncPolySimClient`` methods raise ``ApiError``.

CHANGELOG.md, RELEASING.md and the sync script are not package files, and the
last two are not mirrored, so each check skips where its file is absent (the
clean-venv wheel run, the public mirror). The source-tree run is the gate.

The clean-venv wheel run (RELEASING step 4) copies ``tests/``,
``pyproject.toml``, ``README.md`` and ``scripts/`` into a neutral directory, so
README and the sync script are present there but the files README links
(``CHANGELOG.md``, ``LICENSE``, ``NOTICE``) are not. The README-link check
therefore needs the source tree itself, not just its two inputs.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MIRROR_BLOB = "https://github.com/Bavariance/polysimulator-sdk/blob/main/"


def _read(name: str) -> str:
    path = ROOT / name
    if not path.is_file():
        pytest.skip(f"{name} is not in this tree (wheel run or public mirror)")
    return path.read_text(encoding="utf-8")


def _require_source_tree() -> None:
    # The neutral directory of the clean-venv wheel run has no package sources.
    if not (ROOT / "polysim_sdk").is_dir():
        pytest.skip("needs the SDK source tree, not the clean-venv wheel copy")


def _version() -> str:
    match = re.search(r'^version = "([^"]+)"', _read("pyproject.toml"), re.MULTILINE)
    assert match, "pyproject.toml must declare a version"
    return match.group(1)


def _changelog_section(version: str) -> str:
    changelog = _read("CHANGELOG.md")
    match = re.search(rf"^## {re.escape(version)}\b.*$", changelog, re.MULTILINE)
    assert match, f"CHANGELOG.md has no section for {version}"
    nxt = changelog.find("\n## ", match.end())
    return changelog[match.start() : nxt if nxt != -1 else len(changelog)]


def _release_steps() -> str:
    releasing = _read("RELEASING.md")
    start = releasing.index("**Release steps for ops")
    end = releasing.index("historical", start)
    return releasing[start:end]


def test_changelog_does_not_call_the_version_being_built_published():
    # This tree is what gets built and uploaded, so at build time its own
    # version is never on PyPI yet. Older sections may say "Published".
    section = _changelog_section(_version())
    assert "Published" not in section
    assert "pypi.org/project/polysimulator/" in section, "keep the PyPI link"


def test_readme_mirror_links_name_files_the_sync_publishes():
    _require_source_tree()
    sync = _read("scripts/sync_to_public_repo.sh")
    block = re.search(r"^EXCLUDE=\((.*?)^\)", sync, re.MULTILINE | re.DOTALL)
    assert block, "sync_to_public_repo.sh must keep its EXCLUDE list"
    excluded = {line.split("#")[0].strip() for line in block.group(1).splitlines()} - {""}
    linked = re.findall(re.escape(MIRROR_BLOB) + r"([^)\s#>]+)", _read("README.md"))
    assert "CHANGELOG.md" in linked, "the upgrade note must link the mirror's changelog"
    for rel in linked:
        assert (ROOT / rel).is_file(), f"README links {rel}, which is not in the SDK tree"
        assert rel not in excluded, f"README links {rel}, which the sync never publishes"


def test_release_steps_push_the_mirror_and_check_the_changelog_before_upload():
    steps = _release_steps()
    mirror = steps.index("sync_to_public_repo.sh --dry-run`, then without")
    check = steps.index("raw.githubusercontent.com/Bavariance/polysimulator-sdk/main/CHANGELOG.md")
    upload = steps.index("Upload with the operator's PyPI token")
    assert mirror < check < upload


def test_changelog_names_which_clients_turn_a_missing_split_route_into_a_no_op():
    # Pinned to 0.7.0, the release that shipped split/merge: a later version's
    # section need not mention them, and must not make this check fail.
    section = _changelog_section("0.7.0")
    bullet = next(
        (b for b in section.split("\n- ") if "split_position" in b and "no-op" in b and "404" in b),
        None,
    )
    assert bullet, "CHANGELOG 0.7.0 must keep the split/merge 404 no-op bullet"
    flat = " ".join(bullet.split())
    assert "SecureClient" in flat and "AsyncSecureClient" in flat
    assert "PolySimClient" in flat and "AsyncPolySimClient" in flat
    assert "raise `ApiError`" in flat


def test_pypi_upload_section_requires_the_mirror_changelog_check():
    # Section 3 is where the upload command lives; an operator who jumps there
    # must still meet the mirror check before the irreversible upload.
    releasing = _read("RELEASING.md")
    start = releasing.index("## 3. Real PyPI")
    end = releasing.index("### The `polysim-sdk` deprecation alias", start)
    section = releasing[start:end]
    check = section.index(
        "curl -fsS https://raw.githubusercontent.com/Bavariance/polysimulator-sdk/main/CHANGELOG.md"
    )
    assert check < section.index("python -m twine upload dist/*")


def test_release_gate_results_name_the_tested_revision():
    # A gate result is only evidence for the commit it ran on.
    steps = _read("RELEASING.md")
    start = steps.index("**Release-prep gate run, 2026-11-19**")
    block = steps[start : steps.index("| gate | result |", start)]
    assert re.search(r"\b[0-9a-f]{10}\b", block.replace("74399bb489", "")), (
        "name the PR commit the gates ran on, not only its base"
    )
    assert "record the commit" in _release_steps()


def test_release_docs_pass_in_the_clean_wheel_layout(tmp_path):
    # Rebuild RELEASING step 4's neutral directory and run this file there.
    _require_source_tree()
    (tmp_path / "tests").mkdir()
    shutil.copy(Path(__file__), tmp_path / "tests" / Path(__file__).name)
    for name in ("pyproject.toml", "README.md"):
        shutil.copy(ROOT / name, tmp_path / name)
    if (ROOT / "scripts").is_dir():  # the mirror publishes only some scripts
        shutil.copytree(ROOT / "scripts", tmp_path / "scripts")
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-k",
            "not clean_wheel_layout",
            str(tmp_path / "tests" / Path(__file__).name),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
