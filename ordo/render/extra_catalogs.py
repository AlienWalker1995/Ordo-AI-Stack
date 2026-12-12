"""The source's `extra_service_catalogs:`: dashboard cards for services the stack does not run.

Each entry is the path of a JSON file the operator keeps outside this repo, in the shape of a
`services/<id>/catalog.json` fragment:

    extra_service_catalogs:
      - ../example-app/dashboard-cards.json

    {"cards": [{"id": "example-app", "name": "Example App",
                "url": "https://example-app.example.com/",
                "check": "https://example-app.example.com/health"}]}

`ordo render` validates every card and merges them into out/services-catalog.json, so the dashboard
lists them beside the stack's own cards (a link and a health probe each).

These cards describe services the stack does not manage, so they carry display, link and probe
fields only (ALLOWED_FIELDS). A field that binds a card to a stack service or plugin
(CONTROL_FIELDS) is refused, and so is an id a stack card or a stack service already has: the
dashboard would otherwise show the card as that service, with its start and stop buttons.

Only a render on the host can read the files: ops-controller renders inside its container, where
the operator's paths do not exist. The host's render therefore records the validated cards in
out/extra-service-cards.json (SNAPSHOT_FILE), and a control-plane render (a model switch) merges
that record, so both renders write the same catalog. A changed file takes effect at the next host
render (`ordo apply`).
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

# The host render's record of the validated cards, in out/. Absent when the source lists no catalog.
SNAPSHOT_FILE = "extra-service-cards.json"

REQUIRED_FIELDS = ("id", "name")
# Everything an external card may carry.
ALLOWED_FIELDS = ("id", "name", "description", "category", "order", "port", "url", "check", "hint",
                  "notes", "background", "tailnet_label")
# Stack-card fields that bind a card to a service or plugin of the stack: its lifecycle buttons
# (`ops_service`, `runs_in`), its plugin gate and edge site (`plugin`, `sso_port`, `sso_path`,
# `edge_check`) and its GPU accounting (`has_gpu`).
CONTROL_FIELDS = ("ops_service", "runs_in", "plugin", "sso_port", "sso_path", "edge_check", "has_gpu")

_TEXT_FIELDS = ("name", "description", "category", "hint", "notes")
_URL_FIELDS = ("url", "check")
# A card id names its probe in the dashboard's diagnostics, so it stays short and plain.
_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
# One DNS label: the card's clean name is https://<tailnet_label>.<tailnet domain>/.
_DNS_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def validate_paths(paths: Any) -> None:
    """The shape of the source key itself. Raises ValueError naming the entry at fault."""
    if not isinstance(paths, list):
        raise ValueError("extra_service_catalogs must be a list of JSON file paths")
    seen: set[str] = set()
    for path in paths:
        if not isinstance(path, str) or not path.strip():
            raise ValueError(f"extra_service_catalogs: {path!r} is not a file path")
        if path in seen:
            raise ValueError(f"extra_service_catalogs: {path!r} is listed twice")
        seen.add(path)


def resolve_path(value: str, repo_root: str | Path) -> Path:
    """A relative path resolves against the checkout, the way `site: SECRETS_SOURCE` does."""
    path = Path(value).expanduser()
    return (path if path.is_absolute() else Path(repo_root) / path).resolve()


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_card(where: str, card: Any) -> dict[str, Any]:
    if not isinstance(card, dict):
        raise ValueError(f"{where} must be a mapping of card fields")
    for field in REQUIRED_FIELDS:
        if field not in card:
            raise ValueError(f"{where} (id {card.get('id')!r}) is missing the required field `{field}`")
    card_id = card["id"]
    if not isinstance(card_id, str) or not _ID.match(card_id):
        raise ValueError(f"{where}: id {card_id!r} must match {_ID.pattern}")
    where = f"{where} ({card_id!r})"
    for field in card:
        if field in CONTROL_FIELDS:
            raise ValueError(f"{where} sets `{field}`, which binds a card to a service or plugin of the stack. "
                             f"A card for a service the stack does not manage may carry only {list(ALLOWED_FIELDS)}")
        if field not in ALLOWED_FIELDS:
            raise ValueError(f"{where}: unknown field `{field}` (allowed: {list(ALLOWED_FIELDS)})")
    for field in _TEXT_FIELDS:
        if field in card and (not isinstance(card[field], str) or not card[field].strip()):
            raise ValueError(f"{where}: `{field}` must be a non-empty string")
    for field in _URL_FIELDS:
        value = card.get(field)
        if value is not None and (not isinstance(value, str) or not value.startswith(("http://", "https://"))):
            raise ValueError(f"{where}: `{field}` must start with http:// or https://, got {value!r}")
    if "order" in card and not _is_int(card["order"]):
        raise ValueError(f"{where}: `order` must be a whole number, got {card['order']!r}")
    port = card.get("port")
    if port is not None and not (_is_int(port) and 1 <= port <= 65535):
        raise ValueError(f"{where}: `port` must be a port from 1 to 65535, got {port!r}")
    if "background" in card and not isinstance(card["background"], bool):
        raise ValueError(f"{where}: `background` must be true or false, got {card['background']!r}")
    label = card.get("tailnet_label")
    if "tailnet_label" in card and (not isinstance(label, str) or not _DNS_LABEL.match(label)):
        raise ValueError(f"{where}: `tailnet_label` must be one DNS label ({_DNS_LABEL.pattern}), got {label!r}")
    return dict(card)


def load_catalogs(paths: list[str], repo_root: str | Path) -> list[dict[str, Any]]:
    """Read and validate the listed files: [{"source": <path as written>, "cards": [...]}], in the
    source's order. Raises ValueError naming the file, and the card, at fault."""
    catalogs: list[dict[str, Any]] = []
    owner_of_id: dict[str, str] = {}
    for written in paths:
        path = resolve_path(written, repo_root)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except OSError as e:
            raise ValueError(f"extra_service_catalogs: cannot read {path}: {e}") from None
        except ValueError as e:
            raise ValueError(f"extra_service_catalogs: {path} is not valid JSON: {e}") from None
        raw_cards = data.get("cards") if isinstance(data, dict) else None
        if not isinstance(raw_cards, list):
            raise ValueError(f'extra_service_catalogs: {path} must be {{"cards": [...]}}')
        cards = []
        for index, raw_card in enumerate(raw_cards):
            card = _validate_card(f"extra_service_catalogs: {path}: cards[{index}]", raw_card)
            if card["id"] in owner_of_id:
                raise ValueError(f"extra_service_catalogs: {path}: card {card['id']!r} is already declared "
                                 f"in {owner_of_id[card['id']]}")
            owner_of_id[card["id"]] = str(path)
            cards.append(card)
        catalogs.append({"source": written, "cards": cards})
    return catalogs


def snapshot_text(catalogs: list[dict[str, Any]]) -> str:
    """out/extra-service-cards.json: what the host's render read, for the control plane's renders."""
    return json.dumps({"version": 1, "catalogs": catalogs}, indent=2) + "\n"


def recorded_catalogs(paths: list[str], out_dir: str | Path) -> list[dict[str, Any]]:
    """The catalogs the host's last render recorded in `out_dir`, for a render that cannot read the
    operator's files (ops-controller). Empty when the source lists none, or when no host render
    has recorded them yet: the cards then appear at the next host render."""
    snapshot = Path(out_dir) / SNAPSHOT_FILE
    if not paths or not snapshot.exists():
        return []
    try:
        catalogs = json.loads(snapshot.read_text(encoding="utf-8")).get("catalogs")
    except (OSError, ValueError, AttributeError) as e:
        raise ValueError(f"cannot read {snapshot} ({e}); re-render from the host checkout") from None
    if not isinstance(catalogs, list):
        raise ValueError(f"{snapshot} has no `catalogs` list; re-render from the host checkout")
    return catalogs


def merged_cards(catalogs: list[dict[str, Any]], stack_card_ids: set[str]) -> list[dict[str, Any]]:
    """The cards as the rendered catalog carries them: never gated by a plugin (`plugin: null`) and
    marked `external`, which the dashboard reads to link the card to its own `url`. Raises
    ValueError when a card's id is a stack card's."""
    cards: list[dict[str, Any]] = []
    for catalog in catalogs:
        for card in catalog["cards"]:
            if card["id"] in stack_card_ids:
                raise ValueError(f"extra_service_catalogs: {catalog['source']}: card {card['id']!r} has the id "
                                 "of one of the stack's own cards; give it another id")
            cards.append({**card, "plugin": None, "external": True})
    return cards


def reject_stack_service_ids(catalogs: list[dict[str, Any]], stack_services: Any) -> None:
    """Raise ValueError when a card's id is the name of a compose service the stack renders: the
    dashboard binds a card to the container of that name, lifecycle buttons included."""
    for catalog in catalogs:
        for card in catalog["cards"]:
            if card["id"] in stack_services:
                raise ValueError(f"extra_service_catalogs: {catalog['source']}: card {card['id']!r} has the name "
                                 "of a service the stack runs, so the dashboard would show it as that service "
                                 "(with its start and stop buttons); give it another id")
