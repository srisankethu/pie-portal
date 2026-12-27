"""Every runtime dependency is pinned, including the ones nobody named.

A package added to ``requirements.txt`` without a line in ``constraints.txt``
installs at whatever was released that morning, and nothing says so. That is how
docs/spec went stale on an unchanged tree: see the header of constraints.txt.
"""
from __future__ import annotations

from importlib.metadata import PackageNotFoundError, requires
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

BACKEND = Path(__file__).resolve().parents[1]


def _requirements(name: str) -> list[Requirement]:
    lines = (line.split("#")[0].strip()
             for line in (BACKEND / name).read_text().splitlines())
    return [Requirement(line) for line in lines if line and not line.startswith("-")]


def _closure(roots: list[Requirement]) -> set[str]:
    """Every package the roots install here, extras such as uvicorn[standard]
    included. A dependency behind another platform's marker is not walked."""
    seen: set[tuple[str, str]] = set()
    queue = [(r, extra) for r in roots for extra in {"", *r.extras}]
    while queue:
        req, extra = queue.pop()
        key = (canonicalize_name(req.name), extra)
        if key in seen:
            continue
        seen.add(key)
        try:
            children = requires(req.name) or []
        except PackageNotFoundError as exc:
            raise AssertionError(
                f"{req.name} is required and not installed. Run: "
                "python -m pip install -r backend/requirements-dev.txt") from exc
        for child in map(Requirement, children):
            if child.marker is None or child.marker.evaluate({"extra": extra}):
                queue += [(child, e) for e in {"", *child.extras}]
    return {name for name, _ in seen}


def test_every_runtime_dependency_has_an_exact_pin():
    pins = {canonicalize_name(r.name): str(r.specifier)
            for r in _requirements("constraints.txt")}
    loose = sorted(n for n, spec in pins.items() if not spec.startswith("=="))
    assert not loose, f"constraints.txt must pin exactly: {loose}"

    installed = _closure(_requirements("requirements.txt"))
    assert "pydantic-core" in installed, "the walk did not reach a transitive"
    missing = sorted(installed - pins.keys())
    assert not missing, f"not pinned in backend/constraints.txt: {missing}"


def test_requirements_reads_the_pins():
    """The pins do nothing unless the file every installer names points at them."""
    lines = (BACKEND / "requirements.txt").read_text().splitlines()
    assert "-c constraints.txt" in lines
