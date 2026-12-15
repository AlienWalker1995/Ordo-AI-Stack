"""`extra_service_catalogs:` in ordo.yaml: dashboard cards for services the stack does not run.

The operator lists JSON files kept outside the repo, each `{"cards": [...]}` like a
`services/<id>/catalog.json` fragment. `ordo render` validates the cards and merges them into
out/services-catalog.json, the dashboard's only card source (ordo/render/extra_catalogs.py). These
cards describe services the stack does not manage: a field or an id that would bind one to a stack
service is refused. ops-controller cannot read the operator's files from its container, so it
merges the cards the host's last render recorded in out/.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ordo import cli
from ordo.control.api import ControlPlane
from ordo.control.source import StackSource
from ordo.render import compose, extra_catalogs
from ordo.render.catalog import Catalog
from ordo.render.config import Source
from ordo.render.dashboards import DashboardRegistry
from ordo.render.engine import aggregate_services_catalog, render
from ordo.render.plugins import PluginRegistry

ROOT = Path(__file__).resolve().parents[2]
CATALOG = Catalog.load(ROOT / "catalog" / "models.yaml")
REGISTRY = PluginRegistry.load(ROOT / "services")
DASHBOARDS = DashboardRegistry.load(ROOT / "services")
HARDWARE = {"gpus": [{"vram_gb": 32}], "ram_gb": 128}

EXAMPLE_APP = {"id": "example-app", "name": "Example App", "description": "An app in another project",
               "category": "apps", "order": 45, "url": "https://example-app.example.com/",
               "check": "https://example-app.example.com/health", "hint": "Runs in the example-app project"}
EXAMPLE_API = {"id": "example-api", "name": "Example API", "check": "http://192.0.2.10:8080/health",
               "background": True}


def write_catalog(path: Path, *cards: dict) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"cards": list(cards)}), encoding="utf-8")
    return str(path)


def source(*catalog_paths: str) -> Source:
    return Source.from_dict({"hardware": HARDWARE, "model": "auto", "plugins": "auto",
                             "extra_service_catalogs": list(catalog_paths)})


def render_with(*catalog_paths: str):
    return render(source(*catalog_paths), CATALOG, REGISTRY, dashboards=DASHBOARDS)


def cards_by_id(rendered) -> dict[str, dict]:
    return {card["id"]: card for card in json.loads(rendered.services_catalog_text())["services"]}


def dashboard_label(rendered) -> str:
    return rendered.compose_dict()["services"]["dashboard"]["labels"][compose.RENDERED_CONFIG_LABEL]


# --------------------------------------------------------------------------- #
# the merge
# --------------------------------------------------------------------------- #

def test_extra_cards_are_merged_into_the_rendered_catalog(tmp_path):
    path = write_catalog(tmp_path / "cards.json", EXAMPLE_APP, EXAMPLE_API)
    rendered = render_with(path)
    rendered.write(tmp_path / "out")
    written = json.loads((tmp_path / "out" / "services-catalog.json").read_text(encoding="utf-8"))
    cards = {card["id"]: card for card in written["services"]}
    # Never gated by a plugin, and marked so the dashboard links the card to its own `url`.
    assert cards["example-app"] == {**EXAMPLE_APP, "plugin": None, "external": True}
    assert cards["example-api"] == {**EXAMPLE_API, "plugin": None, "external": True}


def test_the_stacks_own_cards_are_untouched_by_the_merge(tmp_path):
    path = write_catalog(tmp_path / "cards.json", EXAMPLE_APP)
    merged = json.loads(render_with(path).services_catalog_text())["services"]
    stack_only = json.loads(render_with().services_catalog_text())["services"]
    assert [card for card in merged if not card.get("external")] == stack_only


def test_an_extra_card_gets_no_edge_port_even_with_the_id_of_an_edge_site_owner(tmp_path):
    """`sso_port` comes from a stack service's `edge_site`; an external card has none."""
    path = write_catalog(tmp_path / "cards.json", {"id": "example-app", "name": "Example App"})
    assert "sso_port" not in cards_by_id(render_with(path))["example-app"]


def test_extra_cards_sort_into_the_grid_by_order_then_id(tmp_path):
    first = write_catalog(tmp_path / "a.json", {"id": "zz-last", "name": "No order"},
                          {"id": "example-early", "name": "Early", "order": 1})
    second = write_catalog(tmp_path / "b.json", {"id": "aa-last", "name": "No order either"},
                           {"id": "example-mid", "name": "Mid", "order": 45})
    ids = [card["id"] for card in json.loads(render_with(first, second).services_catalog_text())["services"]]
    stack_orders = {card["id"]: card["order"] for card in aggregate_services_catalog()["services"]}
    assert ids[0] == "example-early"
    # A card without `order` goes last, id as the tiebreak (the stack cards' own rule).
    assert ids[-2:] == ["aa-last", "zz-last"]
    before_mid = ids[:ids.index("example-mid")]
    assert all(stack_orders[i] <= 45 for i in before_mid if i in stack_orders)
    assert all(stack_orders[i] >= 45 for i in ids[ids.index("example-mid") + 1:] if i in stack_orders)


# --------------------------------------------------------------------------- #
# no extra catalogs: nothing changes
# --------------------------------------------------------------------------- #

def test_without_extra_catalogs_the_render_is_what_it_was(tmp_path):
    plain = render(Source.from_dict({"hardware": HARDWARE, "model": "auto", "plugins": "auto"}),
                   CATALOG, REGISTRY, dashboards=DASHBOARDS)
    stack_catalog = json.dumps(aggregate_services_catalog(gpu_engine=plain.model.backend), indent=2) + "\n"
    assert plain.services_catalog_text() == stack_catalog
    assert dashboard_label(plain) == compose.rendered_config_digest({"services-catalog.json": stack_catalog})
    plain.write(tmp_path / "plain")
    assert not (tmp_path / "plain" / extra_catalogs.SNAPSHOT_FILE).exists()

    render_with().write(tmp_path / "empty-list")
    plain_files = {p.relative_to(tmp_path / "plain").as_posix(): p.read_bytes()
                   for p in (tmp_path / "plain").rglob("*") if p.is_file()}
    empty_list_files = {p.relative_to(tmp_path / "empty-list").as_posix(): p.read_bytes()
                        for p in (tmp_path / "empty-list").rglob("*") if p.is_file()}
    assert empty_list_files == plain_files


# --------------------------------------------------------------------------- #
# paths
# --------------------------------------------------------------------------- #

def test_a_relative_path_resolves_against_the_checkout(tmp_path):
    """The way `site: SECRETS_SOURCE` does: a file beside the checkout is `../<dir>/<file>`."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    write_catalog(tmp_path / "example-app" / "cards.json", EXAMPLE_APP)
    [catalog] = extra_catalogs.load_catalogs(["../example-app/cards.json"], checkout)
    assert catalog == {"source": "../example-app/cards.json", "cards": [EXAMPLE_APP]}
    assert extra_catalogs.resolve_path("../example-app/cards.json", checkout) == \
        (tmp_path / "example-app" / "cards.json").resolve()


def test_an_absolute_path_is_used_as_written(tmp_path):
    path = write_catalog(tmp_path / "cards.json", EXAMPLE_APP)
    assert extra_catalogs.resolve_path(path, tmp_path / "elsewhere") == Path(path).resolve()


@pytest.mark.parametrize("value, message", [
    ("cards.json", "must be a list"),
    ([7], "7 is not a file path"),
    ([""], "is not a file path"),
    (["a.json", "a.json"], "'a.json' is listed twice"),
])
def test_the_source_key_must_be_a_list_of_distinct_paths(value, message):
    with pytest.raises(ValueError, match=f"extra_service_catalogs.*{message}"):
        Source.from_dict({"extra_service_catalogs": value})


# --------------------------------------------------------------------------- #
# rejections: every error names the file, and the card
# --------------------------------------------------------------------------- #

def test_an_unreadable_file_is_refused_by_name(tmp_path):
    missing = tmp_path / "missing.json"
    with pytest.raises(ValueError, match="extra_service_catalogs: cannot read .*missing.json"):
        render_with(str(missing))


def test_a_file_that_is_not_json_is_refused_by_name(tmp_path):
    path = tmp_path / "cards.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="cards.json is not valid JSON"):
        render_with(str(path))


@pytest.mark.parametrize("document", [[], {"services": []}, {"cards": {}}])
def test_a_file_without_a_cards_list_is_refused_by_name(tmp_path, document):
    path = tmp_path / "cards.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match="cards.json must be"):
        render_with(str(path))


@pytest.mark.parametrize("card, message", [
    ("example-app", r"cards\[0\] must be a mapping"),
    ({"name": "Example App"}, r"cards\[0\] \(id None\) is missing the required field `id`"),
    ({"id": "example-app"}, r"cards\[0\] \(id 'example-app'\) is missing the required field `name`"),
    ({"id": "Example App", "name": "x"}, r"cards\[0\]: id 'Example App' must match"),
    ({"id": 7, "name": "x"}, r"cards\[0\]: id 7 must match"),
    ({**EXAMPLE_APP, "name": " "}, r"cards\[0\] \('example-app'\): `name` must be a non-empty string"),
    ({**EXAMPLE_APP, "hint": 3}, r"cards\[0\] \('example-app'\): `hint` must be a non-empty string"),
    ({**EXAMPLE_APP, "colour": "red"}, r"cards\[0\] \('example-app'\): unknown field `colour`"),
    ({**EXAMPLE_APP, "url": "javascript:alert(1)"}, r"cards\[0\] \('example-app'\): `url` must start with http"),
    ({**EXAMPLE_APP, "check": "file:///etc/passwd"}, r"cards\[0\] \('example-app'\): `check` must start with http"),
    ({**EXAMPLE_APP, "check": 8080}, r"cards\[0\] \('example-app'\): `check` must start with http"),
    ({**EXAMPLE_APP, "order": "first"}, r"cards\[0\] \('example-app'\): `order` must be a whole number"),
    ({**EXAMPLE_APP, "order": True}, r"cards\[0\] \('example-app'\): `order` must be a whole number"),
    ({**EXAMPLE_APP, "port": 70000}, r"cards\[0\] \('example-app'\): `port` must be a port"),
    ({**EXAMPLE_APP, "background": "yes"}, r"cards\[0\] \('example-app'\): `background` must be true or false"),
    ({**EXAMPLE_APP, "tailnet_label": "a.b"}, r"cards\[0\] \('example-app'\): `tailnet_label` must be one DNS label"),
    ({**EXAMPLE_APP, "tailnet_label": None}, r"cards\[0\] \('example-app'\): `tailnet_label` must be one DNS label"),
])
def test_a_malformed_card_is_refused_naming_the_file_and_the_card(tmp_path, card, message):
    path = write_catalog(tmp_path / "cards.json", card)
    with pytest.raises(ValueError, match=f"extra_service_catalogs: .*cards.json: {message}"):
        render_with(path)


@pytest.mark.parametrize("field, value", [
    ("ops_service", "open-webui"), ("runs_in", "agent"), ("plugin", "comfyui"), ("sso_port", 8443),
    ("sso_path", "/ui/"), ("edge_check", "/health"), ("has_gpu", True),
])
def test_a_field_that_binds_a_card_to_the_stack_is_refused(tmp_path, field, value):
    """`ops_service` and `runs_in` aim the Services page's start, stop and restart at a stack
    container; the others gate the card on, or probe it through, a stack plugin's edge site."""
    assert field in extra_catalogs.CONTROL_FIELDS
    path = write_catalog(tmp_path / "cards.json", {**EXAMPLE_APP, field: value})
    with pytest.raises(ValueError, match=f"cards.json: .*'example-app'\\) sets `{field}`.*may carry only"):
        render_with(path)


def test_the_allowed_and_refused_fields_do_not_overlap():
    assert not set(extra_catalogs.ALLOWED_FIELDS) & set(extra_catalogs.CONTROL_FIELDS)
    assert set(extra_catalogs.REQUIRED_FIELDS) <= set(extra_catalogs.ALLOWED_FIELDS)


def test_an_id_declared_twice_in_one_file_is_refused(tmp_path):
    path = write_catalog(tmp_path / "cards.json", EXAMPLE_APP, EXAMPLE_APP)
    with pytest.raises(ValueError, match="cards.json: card 'example-app' is already declared in .*cards.json"):
        render_with(path)


def test_an_id_another_extra_catalog_declares_is_refused_naming_both_files(tmp_path):
    first = write_catalog(tmp_path / "first.json", EXAMPLE_APP)
    second = write_catalog(tmp_path / "second.json", EXAMPLE_APP)
    with pytest.raises(ValueError, match="second.json: card 'example-app' is already declared in .*first.json"):
        render_with(first, second)


def test_the_id_of_a_stack_card_is_refused(tmp_path):
    stack_card_id = aggregate_services_catalog()["services"][0]["id"]
    path = write_catalog(tmp_path / "cards.json", {**EXAMPLE_APP, "id": stack_card_id})
    with pytest.raises(ValueError, match=f"cards.json: card '{stack_card_id}' has the id of one of the stack's"):
        render_with(path)


def test_the_name_of_a_stack_service_without_a_card_is_refused(tmp_path):
    """The dashboard binds a card to the container named like its id, so a card called
    `ops-controller` would show as that service and offer its lifecycle buttons."""
    assert "ops-controller" not in {card["id"] for card in aggregate_services_catalog()["services"]}
    path = write_catalog(tmp_path / "cards.json", {**EXAMPLE_APP, "id": "ops-controller"})
    with pytest.raises(ValueError, match="cards.json: card 'ops-controller' has the name of a service of the stack"):
        render_with(path)


def test_ordo_render_reports_the_error_and_writes_nothing(tmp_path, capsys):
    path = write_catalog(tmp_path / "cards.json", {**EXAMPLE_APP, "ops_service": "open-webui"})
    src = tmp_path / "ordo.yaml"
    src.write_text(json.dumps({"hardware": HARDWARE, "extra_service_catalogs": [path]}), encoding="utf-8")
    out = tmp_path / "out"
    assert cli.main(["--source", str(src), "render", "--out", str(out), "--allow-unset"]) == 1
    assert "sets `ops_service`" in capsys.readouterr().out
    assert not out.exists()


# --------------------------------------------------------------------------- #
# declared versus running: a changed catalog changes the render
# --------------------------------------------------------------------------- #

def test_a_changed_or_removed_extra_catalog_changes_the_dashboards_definition(tmp_path):
    """The dashboard reads the catalog once, at start; its definition carries the catalog's digest,
    so `ordo apply` recreates it when a card is added, edited or removed."""
    path = write_catalog(tmp_path / "cards.json", EXAMPLE_APP)
    with_card = dashboard_label(render_with(path))
    write_catalog(tmp_path / "cards.json", {**EXAMPLE_APP, "name": "Renamed"})
    edited = dashboard_label(render_with(path))
    removed = dashboard_label(render_with())
    assert len({with_card, edited, removed}) == 3


def test_a_render_without_catalogs_removes_the_record_of_the_last_one(tmp_path):
    out = tmp_path / "out"
    render_with(write_catalog(tmp_path / "cards.json", EXAMPLE_APP)).write(out, refresh_bind_configs=True)
    record = json.loads((out / extra_catalogs.SNAPSHOT_FILE).read_text(encoding="utf-8"))
    assert record["catalogs"] == [{"source": str(tmp_path / "cards.json"), "cards": [EXAMPLE_APP]}]
    render_with().write(out, refresh_bind_configs=True)
    assert not (out / extra_catalogs.SNAPSHOT_FILE).exists()


# --------------------------------------------------------------------------- #
# the control plane renders from the host's record
# --------------------------------------------------------------------------- #

def host_write(rendered, out_dir: Path) -> None:
    """Write a render the way the host's commands do: only that path writes the record."""
    rendered.write(out_dir, refresh_bind_configs=True)


def control_plane_source(tmp_path: Path, *catalog_paths: str) -> StackSource:
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    source_path = out / "ordo.yaml"
    source_path.write_text(json.dumps({"hardware": HARDWARE, "model": "auto", "plugins": "auto",
                                       "extra_service_catalogs": list(catalog_paths)}), encoding="utf-8")
    return StackSource(source_path, CATALOG, REGISTRY, out, "digest")


def test_a_control_plane_render_merges_the_cards_the_host_recorded(tmp_path):
    """ops-controller renders inside its container, where the operator's file does not exist. It
    must still write the catalog the host wrote, or every model switch would drop the cards and
    recreate the dashboard."""
    path = write_catalog(tmp_path / "cards.json", EXAMPLE_APP)
    host = render(source(path), CATALOG, REGISTRY)
    stack_source = control_plane_source(tmp_path, path)
    host_write(host, stack_source.out_dir)
    Path(path).unlink()  # out of the control plane's reach

    control = stack_source.render()
    assert control.services_catalog_text() == host.services_catalog_text()
    assert dashboard_label(control) == dashboard_label(host)
    control.write(stack_source.out_dir)
    assert (stack_source.out_dir / extra_catalogs.SNAPSHOT_FILE).read_text(encoding="utf-8") == \
        extra_catalogs.snapshot_text(host.extra_service_catalogs)


def test_a_control_plane_render_before_any_host_render_has_only_the_stacks_cards(tmp_path):
    stack_source = control_plane_source(tmp_path, str(tmp_path / "never-rendered.json"))
    assert not any(card.get("external") for card in cards_by_id(stack_source.render()).values())


@pytest.mark.parametrize("edited_list", [
    ["second.json"],                # another file
    ["first.json", "second.json"],  # one more file
    [],                             # none
])
def test_a_control_plane_render_keeps_the_record_when_the_sources_list_changed(tmp_path, edited_list):
    """The list was edited since the host's last render and a model switch renders before
    `ordo apply`. The edit takes effect at the next host render: until then the control plane
    serves the recorded cards and leaves the record alone, or the cards would vanish from the
    dashboard and stay gone even after the edit is reverted."""
    first = write_catalog(tmp_path / "first.json", EXAMPLE_APP)
    write_catalog(tmp_path / "second.json", EXAMPLE_API)
    host = render(source(first), CATALOG, REGISTRY)
    stack_source = control_plane_source(tmp_path, *[str(tmp_path / name) for name in edited_list])
    host_write(host, stack_source.out_dir)
    record_path = stack_source.out_dir / extra_catalogs.SNAPSHOT_FILE
    recorded = record_path.read_text(encoding="utf-8")

    control = stack_source.render()
    control.write(stack_source.out_dir)

    assert record_path.exists(), "a control-plane render deleted the host's record"
    assert record_path.read_text(encoding="utf-8") == recorded
    assert control.services_catalog_text() == host.services_catalog_text()
    assert dashboard_label(control) == dashboard_label(host)
    assert "example-app" in cards_by_id(stack_source.render())


def test_a_control_plane_render_never_writes_a_record(tmp_path):
    """Only a host render knows what the operator's files hold."""
    stack_source = control_plane_source(tmp_path, str(tmp_path / "never-rendered.json"))
    stack_source.render().write(stack_source.out_dir)
    assert not (stack_source.out_dir / extra_catalogs.SNAPSHOT_FILE).exists()


def test_a_control_plane_render_still_refuses_an_id_the_stack_has_since_taken(tmp_path):
    """The record is checked against the stack on every render: a plugin enabled later may bring
    a service with a recorded card's name."""
    stack_source = control_plane_source(tmp_path, "cards.json")
    record = [{"source": "cards.json", "cards": [{**EXAMPLE_APP, "id": "ops-controller"}]}]
    (stack_source.out_dir / extra_catalogs.SNAPSHOT_FILE).write_text(
        extra_catalogs.snapshot_text(record), encoding="utf-8")
    with pytest.raises(ValueError, match="cards.json: card 'ops-controller' has the name of a service"):
        stack_source.render()


def test_an_unreadable_record_is_an_error_not_an_empty_catalog(tmp_path):
    stack_source = control_plane_source(tmp_path, "cards.json")
    (stack_source.out_dir / extra_catalogs.SNAPSHOT_FILE).write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="re-render from the host checkout"):
        stack_source.render()


# --------------------------------------------------------------------------- #
# the record is validated like the files it was read from
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("record", [
    {"version": 1, "catalogs": [{"source": "cards.json"}]},
    {"version": 1, "catalogs": ["cards.json"]},
    {"version": 1, "catalogs": [{"source": "cards.json", "cards": ["example-app"]}]},
    {"version": 1, "catalogs": [{"source": "cards.json", "cards": [{"name": "Example App"}]}]},
    {"version": 1, "catalogs": [{"source": "cards.json", "cards": [{**EXAMPLE_APP, "ops_service": "open-webui"}]}]},
    {"version": 2, "catalogs": [{"source": "cards.json", "cards": [EXAMPLE_APP]}]},
    {"catalogs": [{"source": "cards.json", "cards": [EXAMPLE_APP]}]},
])
def test_a_malformed_record_is_a_render_error_naming_the_fix(tmp_path, record):
    """A hand-edited record, or one written by another version, must not reach the catalog or
    stop ops-controller with a KeyError: it is refused like a malformed file."""
    stack_source = control_plane_source(tmp_path, "cards.json")
    (stack_source.out_dir / extra_catalogs.SNAPSHOT_FILE).write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ValueError, match="extra-service-cards.json.*re-render from the host checkout"):
        stack_source.render()


# --------------------------------------------------------------------------- #
# review: credentials, tailnet names and the services of disabled plugins
# --------------------------------------------------------------------------- #

# Assembled from parts: a literal URL with a password in it trips the CI secret scanner.
URL_WITH_PASSWORD = "http://" + "user" + ":" + "secret" + "@example-app.example.com/health"


@pytest.mark.parametrize("field", ["url", "check"])
@pytest.mark.parametrize("value", [URL_WITH_PASSWORD,
                                   "https://user@example-app.example.com/", "http:///health"])
def test_a_url_with_credentials_or_no_host_is_refused(tmp_path, field, value):
    """The probe sends no credentials, and the card's link is served to every dashboard reader."""
    path = write_catalog(tmp_path / "cards.json", {**EXAMPLE_APP, field: value})
    with pytest.raises(ValueError, match=f"cards.json: .*'example-app'\\): `{field}` must"):
        render_with(path)
    # The refusal does not repeat a password.
    with pytest.raises(ValueError) as refused:
        render_with(path)
    assert "secret" not in str(refused.value)


@pytest.mark.parametrize("field", ["url", "check"])
@pytest.mark.parametrize("suffix", ["?token=secret", "#token=secret", "?a=1#secret"])
def test_a_url_with_a_query_string_or_fragment_is_refused(tmp_path, field, suffix):
    """A token in the query string or fragment would be served to every dashboard reader, like a
    password in the URL."""
    path = write_catalog(tmp_path / "cards.json", {**EXAMPLE_APP, field: "https://example-app.example.com/" + suffix})
    with pytest.raises(ValueError, match=f"cards.json: .*'example-app'\\): `{field}` must not carry a query "
                                         "string or fragment") as refused:
        render_with(path)
    assert "secret" not in str(refused.value)


@pytest.mark.parametrize("field", ["url", "check"])
def test_a_url_of_another_scheme_is_refused_without_repeating_it(tmp_path, field):
    """The value may hold a token, so no refusal of a `url` or `check` repeats it."""
    path = write_catalog(tmp_path / "cards.json", {**EXAMPLE_APP, field: "example-app.example.com/?token=secret"})
    with pytest.raises(ValueError, match=f"`{field}` must start with http") as refused:
        render_with(path)
    assert "secret" not in str(refused.value)


@pytest.mark.parametrize("value", ["https://example-app.example.com/health?", "https://example-app.example.com/#"])
def test_an_empty_query_string_or_fragment_is_accepted(tmp_path, value):
    path = write_catalog(tmp_path / "cards.json", {**EXAMPLE_APP, "check": value})
    assert cards_by_id(render_with(path))["example-app"]["check"] == value


def test_a_tailnet_label_a_stack_card_uses_is_refused(tmp_path):
    """The label is the card's Open link (https://<label>.<domain>/): a stack card's label would
    send the external card's link to that stack service."""
    stack_label = next(card["tailnet_label"] for card in aggregate_services_catalog()["services"]
                       if card.get("tailnet_label"))
    path = write_catalog(tmp_path / "cards.json", {**EXAMPLE_APP, "tailnet_label": stack_label})
    with pytest.raises(ValueError, match=f"cards.json: card 'example-app' has the `tailnet_label` "
                                         f"'{stack_label}' of the stack's own"):
        render_with(path)


def test_the_name_of_a_disabled_plugins_service_is_refused(tmp_path):
    """Or enabling that plugin later would fail the render on a card accepted today."""
    rendered_services = set(render_with().compose_dict()["services"])
    disabled = sorted({ps.name for plugin in REGISTRY.plugins for ps in plugin.services} - rendered_services)
    assert disabled, "every plugin's services rendered: this test needs one that did not"
    path = write_catalog(tmp_path / "cards.json", {**EXAMPLE_APP, "id": disabled[0]})
    with pytest.raises(ValueError, match=f"cards.json: card '{disabled[0]}' has the name of a service"):
        render_with(path)


def test_the_name_of_a_disabled_mcp_servers_service_is_refused(tmp_path):
    rendered_services = set(render_with().compose_dict()["services"])
    disabled = sorted({plugin.mcp.service_name for plugin in REGISTRY.plugins
                       if plugin.mcp is not None and plugin.mcp.service_name} - rendered_services)
    if not disabled:
        pytest.skip("every registered MCP server is rendered by default")
    path = write_catalog(tmp_path / "cards.json", {**EXAMPLE_APP, "id": disabled[0]})
    with pytest.raises(ValueError, match=f"cards.json: card '{disabled[0]}' has the name of a service"):
        render_with(path)


# --------------------------------------------------------------------------- #
# review: a label two extra cards share, a URL that does not parse, a record with a repeated id
# --------------------------------------------------------------------------- #

def test_a_tailnet_label_another_extra_card_uses_is_refused_naming_both_files(tmp_path):
    """Both cards' Open links would be https://<label>.<domain>/, one name for two services."""
    first = write_catalog(tmp_path / "first.json", {**EXAMPLE_APP, "tailnet_label": "example"})
    second = write_catalog(tmp_path / "second.json", {**EXAMPLE_API, "tailnet_label": "example"})
    with pytest.raises(ValueError, match="second.json: card 'example-api' has the `tailnet_label` 'example' "
                                         "that card 'example-app' in .*first.json already has"):
        render_with(first, second)


def test_a_tailnet_label_used_twice_in_one_file_is_refused(tmp_path):
    path = write_catalog(tmp_path / "cards.json", {**EXAMPLE_APP, "tailnet_label": "example"},
                         {**EXAMPLE_API, "tailnet_label": "example"})
    with pytest.raises(ValueError, match="cards.json: card 'example-api' has the `tailnet_label` 'example' "
                                         "that card 'example-app' in .*cards.json already has"):
        render_with(path)


def test_a_recorded_tailnet_label_two_cards_share_is_refused(tmp_path):
    """A control-plane render merges the record through the same check."""
    stack_source = control_plane_source(tmp_path, "cards.json")
    record = [{"source": "first.json", "cards": [{**EXAMPLE_APP, "tailnet_label": "example"}]},
              {"source": "second.json", "cards": [{**EXAMPLE_API, "tailnet_label": "example"}]}]
    (stack_source.out_dir / extra_catalogs.SNAPSHOT_FILE).write_text(
        extra_catalogs.snapshot_text(record), encoding="utf-8")
    with pytest.raises(ValueError, match="second.json: card 'example-api' has the `tailnet_label` 'example'"):
        stack_source.render()


@pytest.mark.parametrize("field", ["url", "check"])
def test_a_url_that_does_not_parse_is_refused_naming_the_file_and_the_card(tmp_path, field):
    """An unclosed IPv6 bracket fails the URL parser itself: the refusal still names the card."""
    path = write_catalog(tmp_path / "cards.json", {**EXAMPLE_APP, field: "http://[::1/health"})
    with pytest.raises(ValueError, match=f"extra_service_catalogs: .*cards.json: cards\\[0\\] "
                                         f"\\('example-app'\\): `{field}` is not a valid URL") as refused:
        render_with(path)
    assert "::1" not in str(refused.value)


@pytest.mark.parametrize("field", ["url", "check"])
@pytest.mark.parametrize("port", ["99999", "0", "http"])
def test_a_url_with_a_port_outside_1_to_65535_is_refused(tmp_path, field, port):
    """Such a URL can never be reached, so it is refused at render time and not at probe time."""
    path = write_catalog(tmp_path / "cards.json", {**EXAMPLE_APP, field: f"http://example-app.example.com:{port}/"})
    with pytest.raises(ValueError, match=f"cards.json: .*'example-app'\\): `{field}` must name a port "
                                         "from 1 to 65535"):
        render_with(path)


@pytest.mark.parametrize("value", ["http://example-app.example.com:1/", "http://example-app.example.com:65535/",
                                   "http://[::1]:8080/health"])
def test_a_url_with_a_port_from_1_to_65535_is_accepted(tmp_path, value):
    path = write_catalog(tmp_path / "cards.json", {**EXAMPLE_APP, "check": value})
    assert cards_by_id(render_with(path))["example-app"]["check"] == value


@pytest.mark.parametrize("entries", [
    # the same id in two entries
    [{"source": "first.json", "cards": [EXAMPLE_APP]}, {"source": "second.json", "cards": [EXAMPLE_APP]}],
    # the same id twice in one entry
    [{"source": "first.json", "cards": [EXAMPLE_APP, EXAMPLE_APP]}],
])
def test_a_record_with_an_id_declared_twice_is_refused_naming_the_fix(tmp_path, entries):
    """A hand-edited record must not render two catalog cards with one id: the host's render
    refuses that in the files, so the record is held to the same rule."""
    stack_source = control_plane_source(tmp_path, "cards.json")
    (stack_source.out_dir / extra_catalogs.SNAPSHOT_FILE).write_text(
        extra_catalogs.snapshot_text(entries), encoding="utf-8")
    with pytest.raises(ValueError, match="extra-service-cards.json: .*card 'example-app' is already declared in "
                                         "first.json; re-render from the host checkout"):
        stack_source.render()


# --------------------------------------------------------------------------- #
# review: a record ops-controller cannot use must not keep it from starting
# --------------------------------------------------------------------------- #

UNUSABLE_RECORDS = {
    "truncated": '{"version": 1, "catalogs": [{"source": "cards.json", "ca',
    "another version": json.dumps({"version": extra_catalogs.SNAPSHOT_VERSION + 1,
                                   "catalogs": [{"source": "cards.json", "cards": [EXAMPLE_APP]}]}),
    "hand-edited to a stack service's id": extra_catalogs.snapshot_text(
        [{"source": "cards.json", "cards": [{**EXAMPLE_APP, "id": "ops-controller"}]}]),
}


@pytest.mark.parametrize("record_text", UNUSABLE_RECORDS.values(), ids=UNUSABLE_RECORDS.keys())
def test_startup_renders_without_a_record_it_cannot_use_and_says_so(tmp_path, capsys, record_text):
    """`ordo serve` registers the GPU residents from a render before the API is up. The cards are
    display only: a record this process cannot use must not keep the control plane down until the
    host re-renders, so the startup render leaves the cards out and names the record once."""
    stack_source = control_plane_source(tmp_path, "cards.json")
    record_path = stack_source.out_dir / extra_catalogs.SNAPSHOT_FILE
    record_path.write_text(record_text, encoding="utf-8")
    without_cards = render(Source.load(stack_source.path), CATALOG, REGISTRY, extra_service_catalogs=[])

    started = stack_source.startup_render(Source.load(stack_source.path))

    assert started.services_catalog_text() == without_cards.services_catalog_text()
    assert started.gpu_inventory() == without_cards.gpu_inventory()
    warning = capsys.readouterr().err
    assert warning.count("\n") == 1, warning
    assert "WARNING" in warning and str(record_path) in warning and "ordo apply" in warning
    assert record_path.read_text(encoding="utf-8") == record_text, "only a host render rewrites the record"


@pytest.mark.parametrize("record_text", UNUSABLE_RECORDS.values(), ids=UNUSABLE_RECORDS.keys())
def test_after_such_a_startup_status_reports_the_record_and_a_model_switch_is_refused(tmp_path, record_text):
    """Only the startup render leaves the cards out. Every later render still refuses the record,
    so the fault stays in `GET /status` and no operator action renders a catalog without the cards."""
    stack_source = control_plane_source(tmp_path, "cards.json")
    (stack_source.out_dir / extra_catalogs.SNAPSHOT_FILE).write_text(record_text, encoding="utf-8")
    control_plane = ControlPlane(stack_source.path, CATALOG, REGISTRY, stack_source.out_dir)
    control_plane.source.startup_render(Source.load(stack_source.path))
    source_text = stack_source.path.read_text(encoding="utf-8")

    code, status = control_plane.route("GET", "/status")
    assert code == 200
    assert "manifest" not in status
    assert "cards.json" in status["render_error"] or extra_catalogs.SNAPSHOT_FILE in status["render_error"]
    with pytest.raises(ValueError):
        control_plane.set_model_config({"model": "auto"})
    assert stack_source.path.read_text(encoding="utf-8") == source_text


def test_startup_uses_a_readable_record(tmp_path, capsys):
    path = write_catalog(tmp_path / "cards.json", EXAMPLE_APP)
    stack_source = control_plane_source(tmp_path, path)
    host_write(render(source(path), CATALOG, REGISTRY), stack_source.out_dir)

    started = stack_source.startup_render(Source.load(stack_source.path))

    assert cards_by_id(started)["example-app"]["external"] is True
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("record_text", [None, UNUSABLE_RECORDS["truncated"]], ids=["no record", "truncated record"])
def test_startup_still_refuses_a_source_that_does_not_render(tmp_path, record_text):
    """Only the record's fault is set aside: a source that does not render without the cards
    either stops the startup as it did before."""
    stack_source = control_plane_source(tmp_path, "cards.json")
    if record_text is not None:
        (stack_source.out_dir / extra_catalogs.SNAPSHOT_FILE).write_text(record_text, encoding="utf-8")
    broken = Source.from_dict({"hardware": HARDWARE, "model": "a-model-this-catalog-lacks", "plugins": "auto"})
    with pytest.raises(ValueError, match="a-model-this-catalog-lacks"):
        stack_source.startup_render(broken)
