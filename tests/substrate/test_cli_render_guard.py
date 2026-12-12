"""The bare-`ordo render` anti-clobber guard.

Root cause of the 2026-07-15 SSO outage: `--source` defaulted to `ordo.example.yaml`, so a bare
`ordo render` on the operator box rendered the PUBLIC EXAMPLE into `./out` and stripped the
operator's host-paths (BASE_PATH/DATA_PATH/…) out of `.env` → the oauth2-proxy allowlist mount
resolved to an empty fabricated dir → zero-email allowlist → deny-all.

The guarantee: when `--source` is NOT passed explicitly AND the target `--out` already holds an
`ordo.yaml`, render from that file (the operator's real source), not the example, unless `--force`
is given. An explicit `--source` is always honoured (CI passes `--source ordo.example.yaml`). Every
other command resolves an absent `--source` the same way (test_cli_default_source.py).

A second guard: a source that leaves a value the rendered compose requires (`${BASE_PATH:?...}`)
unset is refused before anything is written, naming the keys and `ordo init`. The example is such
a source, so rendering it takes `--allow-unset` (the CI smoke passes it).
"""
from __future__ import annotations

from pathlib import Path

from ordo import cli
from ordo.render import stack

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "ordo.example.yaml"

# A minimal operator source: a real host BASE_PATH the example does NOT carry (example is `site: {}`).
OPERATOR_ORDO_YAML = """\
hardware: {gpus: [{name: op-gpu, vram_gb: 32}], ram_gb: 128, cpu_cores: 32, platform: Linux}
model: auto
tier: auto
plugins: [edge]
site:
  BASE_PATH: /srv/operator/ordo
  DATA_PATH: /srv/operator/ordo/data
  CADDY_BIND: 127.0.0.1
  CADDY_TAILNET_HOSTNAME: host.example.ts.net
  CADDY_TAILNET_DOMAIN: example.ts.net
  SSO_ALLOWED_EMAILS: me@example.com
"""


def _read_env(out: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for line in (out / ".env").read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            env[k] = v
    return env


def test_bare_render_into_populated_outdir_does_not_clobber_with_example(tmp_path, capsys):
    """No `--source`: an out-dir holding a differing ordo.yaml is rendered FROM, so the operator's
    BASE_PATH survives (the example, `site: {}`, would have dropped it — the outage)."""
    out = tmp_path / "out"
    out.mkdir()
    (out / "ordo.yaml").write_text(OPERATOR_ORDO_YAML, encoding="utf-8")

    rc = cli.main(["render", "--out", str(out)])
    assert rc == 0

    env = _read_env(out)
    assert env.get("BASE_PATH") == "/srv/operator/ordo", (
        "bare render clobbered the operator source with the example — BASE_PATH lost")
    assert f"source: {out / 'ordo.yaml'} (--source not given)" in capsys.readouterr().err


def test_explicit_example_source_still_renders(tmp_path):
    """CI path: an EXPLICIT `--source ordo.example.yaml` is honoured even when out/ has its own
    ordo.yaml — source_explicit short-circuits the guard. The example has no BASE_PATH."""
    out = tmp_path / "out"
    out.mkdir()
    (out / "ordo.yaml").write_text(OPERATOR_ORDO_YAML, encoding="utf-8")

    rc = cli.main(["--source", str(EXAMPLE), "render", "--out", str(out), "--allow-unset"])
    assert rc == 0
    assert "BASE_PATH" not in _read_env(out)  # rendered the example, not the operator source


def test_force_renders_example_over_populated_outdir(tmp_path):
    """`--force` is the explicit escape hatch: render the default/example even though out/ holds a
    differing ordo.yaml (operator opts in to the clobber)."""
    out = tmp_path / "out"
    out.mkdir()
    (out / "ordo.yaml").write_text(OPERATOR_ORDO_YAML, encoding="utf-8")

    rc = cli.main(["render", "--out", str(out), "--force", "--allow-unset"])
    assert rc == 0
    assert "BASE_PATH" not in _read_env(out)  # forced example render, operator source ignored


def test_bare_render_on_a_fresh_checkout_is_refused_and_names_ordo_init(tmp_path, capsys):
    """No out/ordo.yaml: the source is the example, which sets no BASE_PATH or DATA_PATH. The
    rendered compose guards every host bind with `${BASE_PATH:?...}`, so `docker compose` would
    refuse the whole file. The render says so first, and writes nothing."""
    out = tmp_path / "out"
    rc = cli.main(["render", "--out", str(out)])
    assert rc == 1
    assert not out.exists()
    printed = capsys.readouterr().out
    assert "BASE_PATH" in printed and "DATA_PATH" in printed
    assert "ordo init" in printed


def test_an_explicit_source_missing_a_required_value_is_refused_too(tmp_path, capsys):
    src = tmp_path / "ordo.yaml"
    src.write_text(OPERATOR_ORDO_YAML.replace("  DATA_PATH: /srv/operator/ordo/data\n", ""), encoding="utf-8")
    out = tmp_path / "out"
    assert cli.main(["render", "--source", str(src), "--out", str(out)]) == 1
    assert not out.exists()
    printed = capsys.readouterr().out
    assert "DATA_PATH" in printed and "BASE_PATH" not in printed.replace("${BASE_PATH", "")
    assert str(src) in printed


def test_allow_unset_writes_the_render_and_names_what_is_unset(tmp_path, capsys):
    """The template check (CI's fresh-install smoke): the files are written, and the operator is
    still told the stack cannot start as rendered."""
    out = tmp_path / "out"
    assert cli.main(["render", "--out", str(out), "--allow-unset"]) == 0
    assert (out / ".env").exists() and (out / "docker-compose.yml").exists()
    warning = capsys.readouterr().err
    assert "BASE_PATH" in warning and "DATA_PATH" in warning


def test_unset_required_vars_reads_only_the_fail_loud_guards():
    doc = {"services": {"a": {"volumes": ["${BASE_PATH:?BASE_PATH must be set}/x:/x", "${DATA_PATH:?}/y:/y"],
                              "image": "${IMAGE:-busybox}",
                              "environment": {"TOKEN": "${TOKEN}", "EMPTY": "${EMPTY:?must be set}",
                                              "MAY_BE_EMPTY": "${MAY_BE_EMPTY?missing from the render}"}}}}
    env = {"BASE_PATH": "/srv/ordo", "EMPTY": "", "MAY_BE_EMPTY": ""}
    assert stack.unset_required_vars(doc, env) == ["DATA_PATH", "EMPTY"]
    assert stack.unset_required_vars(doc, {"BASE_PATH": "/srv/ordo"}) == ["DATA_PATH", "EMPTY", "MAY_BE_EMPTY"]
    assert stack.unset_required_vars(doc, {**env, "DATA_PATH": "/srv/data", "EMPTY": "x"}) == []
