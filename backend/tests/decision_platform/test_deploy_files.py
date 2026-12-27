"""The self-hosted stack does what its own instructions say.

``compose.yaml`` hands the backend its settings one name at a time, and the
image receives its files one ``COPY`` at a time. A name or a file left out of
either fails nothing here and nothing at build: the setting reads as unset, and
the first release stops after the migration with no account in the database.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
COMPOSE = yaml.safe_load((REPO / "compose.yaml").read_text(encoding="utf-8"))
EXAMPLE = (REPO / "deploy" / "production.env.example").read_text(encoding="utf-8")


def _documented() -> set[str]:
    """Every setting the template names, those left commented out included:
    uncommenting one is how it is meant to be used."""
    return set(re.findall(r"^#? ?([A-Z][A-Z0-9_]+)=", EXAMPLE, re.MULTILINE))


def _read_by_the_app() -> set[str]:
    source = "\n".join(p.read_text(encoding="utf-8")
                       for p in (REPO / "backend" / "app").rglob("*.py"))
    return set(re.findall(
        r"""environ(?:\.get\(|\[)\s*["']([A-Z0-9_]+)["']""", source))


@pytest.mark.parametrize("service", ["api", "worker", "release"])
def test_every_documented_setting_reaches_the_container(service):
    wanted = _documented() & _read_by_the_app()
    assert len(wanted) > 30, "the template or the scan is not being read"
    assert wanted - set(COMPOSE["services"][service]["environment"]) == set()


def test_a_setting_reaches_the_container_as_the_operator_wrote_it():
    """Named and not wired: ``ALERT_WEBHOOK: ""`` would pass the test above."""
    env = COMPOSE["services"]["api"]["environment"]
    for name in _documented() & _read_by_the_app():
        assert f"${{{name}:" in str(env[name]), name


def test_the_rest_of_the_template_is_read_by_the_stack_itself():
    """What the backend does not read is for compose, such as the public
    address. A name neither reads is an instruction that does nothing."""
    text = (REPO / "compose.yaml").read_text(encoding="utf-8")
    assert {n for n in _documented() if f"${{{n}:" not in text} == set()


def test_a_redeploy_rebuilds_the_catalogues_its_new_disk_has_lost():
    """No volume holds them and the image cannot: each is decoded from price
    lists in the database. So start-up is what brings them back, here and in
    the hosted recipe, unless the operator turns it off."""
    api = COMPOSE["services"]["api"]
    assert "volumes" not in api
    assert api["environment"]["AUTO_BUILD_CATALOG"] == "${AUTO_BUILD_CATALOG:-1}"
    hosted = (REPO / "docs" / "hosting-free-tier.md").read_text(encoding="utf-8")
    assert not re.search(r"^\s*AUTO_BUILD_CATALOG=0", hosted, re.MULTILINE)


def test_the_image_holds_every_file_the_release_step_runs():
    script = (REPO / "deploy" / "release.sh").read_text(encoding="utf-8")
    runs = set(re.findall(r"^python \.\./(deploy/\S+)", script, re.MULTILINE))
    assert runs == {"deploy/provision_app_role.py"}
    dockerfile = (REPO / "deploy" / "backend.Dockerfile").read_text(encoding="utf-8")
    copied = {name for line in re.findall(r"^COPY (.+)$", dockerfile, re.MULTILINE)
              for name in line.split()[:-1]}
    assert runs | {"deploy/release.sh"} <= copied
