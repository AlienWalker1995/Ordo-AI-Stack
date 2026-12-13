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
that record, so both renders write the same catalog. A changed file, or a changed list in the
source, takes effect at the next host render (`ordo apply`): only a host render writes or removes
the record, and a control-plane render merges it as it is, whatever the source lists by then.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, urlsplit

# The host render's record of the validated cards, in out/. Absent when the source lists no catalog.
SNAPSHOT_FILE = "extra-service-cards.json"
# The record's format. A record of another version is refused, not guessed at.
SNAPSHOT_VERSION = 1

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


def _has_usable_port(url: SplitResult) -> bool:
    """True when the URL names no port, or one from 1 to 65535. Reading `port` raises ValueError
    for a port that is not a number, or one above 65535."""
    try:
        return url.port is None or url.port >= 1
    except ValueError:
        return False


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
        if value is None:
            continue
        # The value is left out of every message below: it may hold a credential or a token.
        if not isinstance(value, str) or not value.startswith(("http://", "https://")):
            raise ValueError(f"{where}: `{field}` must start with http:// or https://")
        try:
            url = urlsplit(value)
        except ValueError:
            # The parser's own error (an unclosed IPv6 bracket) names neither the file nor the card.
            raise ValueError(f"{where}: `{field}` is not a valid URL") from None
        if url.username is not None or url.password is not None:
            raise ValueError(f"{where}: `{field}` must not carry a user name or password (user:password@host). "
                             "The probe sends no credentials, and the dashboard serves the link to every reader")
        if url.query or url.fragment:
            raise ValueError(f"{where}: `{field}` must not carry a query string or fragment (?key=value, #name). "
                             "The dashboard serves the card to every reader, so a token there would be public")
        if not url.hostname:
            raise ValueError(f"{where}: `{field}` must name a host")
        if not _has_usable_port(url):
            raise ValueError(f"{where}: `{field}` must name a port from 1 to 65535, or none")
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
    return json.dumps({"version": SNAPSHOT_VERSION, "catalogs": catalogs}, indent=2) + "\n"


def recorded_catalogs(out_dir: str | Path) -> list[dict[str, Any]]:
    """The catalogs the host's last render recorded in `out_dir`, for a render that cannot read the
    operator's files (ops-controller). Empty when there is no record: the last host render listed
    no catalog, or there has been none yet.

    The source's list is not consulted. A list edited since the last host render is an edit that
    render has not applied yet, so the recorded cards stay until it does.

    The record is validated like the files it was read from (each card, and one id per card across
    every entry), so a hand-edited one, or one another version wrote, is a ValueError naming the
    fix and never a card the host's render would refuse."""
    snapshot = Path(out_dir) / SNAPSHOT_FILE
    if not snapshot.exists():
        return []
    fix = "re-render from the host checkout"
    try:
        record = json.loads(snapshot.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"cannot read {snapshot} ({e}); {fix}") from None
    if not isinstance(record, dict) or record.get("version") != SNAPSHOT_VERSION:
        raise ValueError(f"{snapshot} is not a version {SNAPSHOT_VERSION} record; {fix}")
    entries = record.get("catalogs")
    if not isinstance(entries, list):
        raise ValueError(f"{snapshot} has no `catalogs` list; {fix}")
    catalogs: list[dict[str, Any]] = []
    owner_of_id: dict[str, str] = {}
    for index, entry in enumerate(entries):
        where = f"{snapshot}: catalogs[{index}]"
        if not isinstance(entry, dict) or not isinstance(entry.get("source"), str) \
                or not isinstance(entry.get("cards"), list):
            raise ValueError(f"{where} must be {{source, cards}}; {fix}")
        try:
            cards = [_validate_card(f"{where} ({entry['source']}): cards[{card_index}]", card)
                     for card_index, card in enumerate(entry["cards"])]
        except ValueError as e:
            raise ValueError(f"{e}; {fix}") from None
        for card in cards:
            if card["id"] in owner_of_id:
                raise ValueError(f"{where} ({entry['source']}): card {card['id']!r} is already declared "
                                 f"in {owner_of_id[card['id']]}; {fix}")
            owner_of_id[card["id"]] = entry["source"]
        catalogs.append({"source": entry["source"], "cards": cards})
    return catalogs


def merged_cards(catalogs: list[dict[str, Any]], stack_cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The cards as the rendered catalog carries them: never gated by a plugin (`plugin: null`) and
    marked `external`, which the dashboard reads to link the card to its own `url`. Raises
    ValueError when a card's id or `tailnet_label` is a stack card's: the label is the card's Open
    link, so a stack card's would point the external card at that stack service. Two extra cards
    with one `tailnet_label` are refused too: both links would open the same name."""
    stack_card_ids = {str(card.get("id")) for card in stack_cards}
    stack_labels = {card["tailnet_label"] for card in stack_cards if card.get("tailnet_label")}
    # tailnet_label -> "card '<id>' in <source>", for the extra cards seen so far.
    owner_of_label: dict[str, str] = {}
    cards: list[dict[str, Any]] = []
    for catalog in catalogs:
        for card in catalog["cards"]:
            if card["id"] in stack_card_ids:
                raise ValueError(f"extra_service_catalogs: {catalog['source']}: card {card['id']!r} has the id "
                                 "of one of the stack's own cards; give it another id")
            if card.get("tailnet_label") in stack_labels:
                raise ValueError(f"extra_service_catalogs: {catalog['source']}: card {card['id']!r} has the "
                                 f"`tailnet_label` {card['tailnet_label']!r} of the stack's own service; "
                                 "give it another label")
            label = card.get("tailnet_label")
            if label in owner_of_label:
                raise ValueError(f"extra_service_catalogs: {catalog['source']}: card {card['id']!r} has the "
                                 f"`tailnet_label` {label!r} that {owner_of_label[label]} already has; "
                                 "give it another label")
            if label:
                owner_of_label[label] = f"card {card['id']!r} in {catalog['source']}"
            cards.append({**card, "plugin": None, "external": True})
    return cards


def reject_stack_service_ids(catalogs: list[dict[str, Any]], stack_services: Any) -> None:
    """Raise ValueError when a card's id is the name of a compose service of the stack: the
    dashboard binds a card to the container of that name, lifecycle buttons included.
    `stack_services` holds the services of every registered plugin, enabled or not, so enabling a
    plugin later never collides with a card accepted today."""
    for catalog in catalogs:
        for card in catalog["cards"]:
            if card["id"] in stack_services:
                raise ValueError(f"extra_service_catalogs: {catalog['source']}: card {card['id']!r} has the name "
                                 "of a service of the stack, so the dashboard would show it as that service "
                                 "(with its start and stop buttons); give it another id")
