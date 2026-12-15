"""Operator mounts: a `site:` value mounted into a service as a host folder or an operator volume.

The two things this must never do are locked here: turn an operator's volume name into a new, empty
project volume (a service would then write to local disk instead of the operator's storage), and
let `ordo backup` snapshot storage that is not the stack's.
"""
from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from ordo.host import backup
from ordo.render import operator_mounts
from ordo.render.catalog import Catalog
from ordo.render.config import Source
from ordo.render.engine import render
from ordo.render.operator_mounts import OperatorMount
from ordo.render.plugins import PluginRegistry, PluginService

ROOT = Path(__file__).resolve().parents[2]
CATALOG = Catalog.load(ROOT / "catalog" / "models.yaml")
REGISTRY = PluginRegistry.load(ROOT / "services")
HARDWARE = {"gpus": [], "ram_gb": 64, "cpu_cores": 16}

PLAIN = OperatorMount(key="UPLOADS", target="/data")
LIBRARIES = OperatorMount(key="LIBRARIES", target="/libraries", read_only=True, named=True)


def _composed(mount: OperatorMount, site: dict) -> list[str]:
    return [m.compose() for m in mount.volumes(site)]


# ── the manifest declaration ────────────────────────────────────────────────────

def test_a_service_manifest_declares_its_operator_mounts():
    service = PluginService.from_dict({"name": "x", "image": "x", "operator_mounts": [
        {"key": "UPLOADS", "target": "/data"},
        {"key": "LIBRARIES", "target": "/libraries", "read_only": True, "named": True},
    ]})
    assert service.operator_mounts == (PLAIN, LIBRARIES)


@pytest.mark.parametrize("entry, message", [
    ("UPLOADS", "must be"),
    ({"key": "UPLOADS"}, "must be"),
    ({"key": "UPLOADS", "target": "/data", "mode": "ro"}, "must be"),
    ({"key": "uploads", "target": "/data"}, "UPPER_SNAKE"),
    ({"key": "UPLOADS", "target": "data"}, "absolute container path"),
    ({"key": "UPLOADS", "target": "/data/"}, "absolute container path"),
    ({"key": "UPLOADS", "target": "/data", "read_only": "yes"}, "true or false"),
])
def test_a_malformed_declaration_is_refused(entry, message):
    with pytest.raises(ValueError, match=message):
        operator_mounts.parse("service 'x'", [entry])


def test_one_site_key_cannot_be_mounted_twice():
    with pytest.raises(ValueError, match="more than once"):
        operator_mounts.parse("service 'x'", [{"key": "UPLOADS", "target": "/a"}, {"key": "UPLOADS", "target": "/b"}])


# ── a site value is a host folder or a volume name ──────────────────────────────

def test_an_absolute_path_is_a_bind_mount():
    assert _composed(PLAIN, {"UPLOADS": "/srv/immich/"}) == ["/srv/immich:/data"]
    assert _composed(PLAIN, {"UPLOADS": "C:/immich"}) == ["C:/immich:/data"]


def test_a_bare_name_is_an_operator_volume_mounted_nocopy():
    """`nocopy`: Docker must not fill the operator's storage from the image or set its owner."""
    mount, = PLAIN.volumes({"UPLOADS": "immich-upload"})
    assert mount.is_volume
    assert mount.compose() == "immich-upload:/data:nocopy"


def test_an_unset_or_blank_key_mounts_nothing():
    assert PLAIN.volumes({}) == []
    assert PLAIN.volumes({"UPLOADS": "  "}) == []
    assert LIBRARIES.volumes({"LIBRARIES": ""}) == []


def test_a_named_mount_takes_a_list_and_mounts_each_under_its_name():
    site = {"LIBRARIES": "family=photos-family, scans=/srv/photos/scans"}
    assert _composed(LIBRARIES, site) == [
        "photos-family:/libraries/family:ro,nocopy",
        "/srv/photos/scans:/libraries/scans:ro",
    ]


@pytest.mark.parametrize("value, message", [
    ("/srv/photos", "name=source"),
    ("Family=/srv/photos", "name=source"),
    ("family=/srv/a,family=/srv/b", "twice"),
    ("family=", "empty source"),
])
def test_a_malformed_named_list_is_refused(value, message):
    with pytest.raises(ValueError, match=message):
        LIBRARIES.volumes({"LIBRARIES": value})


@pytest.mark.parametrize("source", [
    "relative/path", "./photos", "C:\\photos", "/srv/$HOME/photos", "/srv/../etc", "/srv/a:/b", "has space",
])
def test_a_source_that_is_neither_a_path_nor_a_volume_name_is_refused(source):
    with pytest.raises(ValueError, match="site: UPLOADS"):
        PLAIN.volumes({"UPLOADS": source})


def test_two_mounts_at_one_container_path_are_refused():
    mounts = [OperatorMount(key="A", target="/data"), OperatorMount(key="B", target="/data")]
    with pytest.raises(ValueError, match="collide"):
        operator_mounts.resolve(mounts, {"A": "/srv/a", "B": "/srv/b"})


# ── the render ──────────────────────────────────────────────────────────────────

SITE = {"IMMICH_UPLOAD_LOCATION": "immich-upload",
        "IMMICH_LIBRARIES": "family=photos-family,scans=/srv/photos/scans"}


def _render(site=SITE, registry=REGISTRY):
    return render(Source.from_dict({"hardware": HARDWARE, "plugins": ["immich"], "site": site}), CATALOG, registry)


def test_an_operator_volume_is_external_so_compose_never_creates_it():
    """A plain top-level entry would make compose create an empty `<project>_<name>` volume on local
    disk and start the service on it. `external` makes compose use the operator's volume by its own
    name and refuse to start while it does not exist."""
    rc = _render()
    assert rc.operator_volumes == ("immich-upload", "photos-family")
    volumes = rc.compose_dict()["volumes"]
    assert volumes["immich-upload"] == {"name": "immich-upload", "external": True}
    assert volumes["photos-family"] == {"name": "photos-family", "external": True}
    assert volumes["immich-db-data"] is None, "the stack's own volumes stay project volumes"
    assert "/srv/photos/scans" not in volumes


def test_a_host_folder_declares_no_volume():
    rc = _render({"IMMICH_UPLOAD_LOCATION": "/srv/immich"})
    assert rc.operator_volumes == ()
    assert all(spec is None for spec in rc.compose_dict()["volumes"].values())


def test_ordo_backup_never_saves_an_operator_volume():
    rc = _render()
    assert rc.backup["immich-upload"] == rc.backup["photos-family"] == "skip"
    assert rc.manifest()["backup"]["immich-upload"] == "skip"
    plans = {p.volume: p for p in backup.plan(rc.compose_dict(), rc.manifest()["backup"], project="ordo", env={})}
    assert plans["immich-upload"].method == "skip" and plans["immich-upload"].docker_volume == "immich-upload"
    assert plans["immich-upload"].stopped_for_backup() == ()
    assert plans["immich-upload"].stopped_for_restore() == ()


def test_an_operator_volume_cannot_take_the_name_of_a_stack_volume():
    """`immich-db-data` named as the upload location would turn the database's own volume external."""
    with pytest.raises(ValueError, match="immich-db-data"):
        _render({"IMMICH_UPLOAD_LOCATION": "immich-db-data"})


def test_a_service_without_operator_mounts_renders_as_before():
    plain = PluginRegistry([dataclasses.replace(
        p, services=tuple(dataclasses.replace(s, operator_mounts=()) for s in p.services))
        for p in REGISTRY.plugins])
    rc = _render({"IMMICH_UPLOAD_LOCATION": "immich-upload"}, registry=plain)
    assert rc.operator_volumes == ()
    assert "immich-upload" not in (rc.compose_dict().get("volumes") or {})
