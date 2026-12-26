"""Tests for YAML configuration loading and location resolution."""

from __future__ import annotations

from pathlib import Path

import pytest

from po_valley_meteo.config import load_config, resolve_config_path, resolve_location


def test_load_example_config() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")

    assert cfg.default_location == "milano_centro"
    assert "milano_centro" in cfg.aliases
    assert cfg.aliases["monza"].dpc_zone == "IM-09"
    assert "commute_esempio" in cfg.routes
    assert cfg.routes["commute_esempio"].return_time == "18:30"
    assert cfg.briefing_thresholds.notify_if_bike_below == 65
    assert cfg.cache.db_path == str((repo_root / ".cache/po_valley_meteo.db").resolve())


def test_cache_db_path_resolution(tmp_path: Path) -> None:
    rel_cfg = tmp_path / "rel.yaml"
    rel_cfg.write_text("cache:\n  db_path: data/local.db\n", encoding="utf-8")
    assert load_config(path=rel_cfg).cache.db_path == str((tmp_path / "data/local.db").resolve())

    mem_cfg = tmp_path / "mem.yaml"
    mem_cfg.write_text('cache:\n  db_path: ":memory:"\n', encoding="utf-8")
    assert load_config(path=mem_cfg).cache.db_path == ":memory:"

    abs_db = (tmp_path / "abs.db").resolve()
    abs_cfg = tmp_path / "abs.yaml"
    abs_cfg.write_text(f'cache:\n  db_path: "{abs_db.as_posix()}"\n', encoding="utf-8")
    assert load_config(path=abs_cfg).cache.db_path == abs_db.as_posix()


def test_config_precedence_local_over_example(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PO_VALLEY_CONFIG", raising=False)
    example = tmp_path / "config.example.yaml"
    example.write_text("default_location: example_loc\n", encoding="utf-8")

    assert resolve_config_path(base_dir=tmp_path) == example

    local = tmp_path / "config.local.yaml"
    local.write_text("default_location: local_loc\n", encoding="utf-8")

    assert resolve_config_path(base_dir=tmp_path) == local
    cfg = load_config(base_dir=tmp_path)
    assert cfg.default_location == "local_loc"


def test_config_env_var_overrides_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.local.yaml").write_text("default_location: local\n", encoding="utf-8")
    env_file = tmp_path / "custom.yaml"
    env_file.write_text("default_location: from_env\n", encoding="utf-8")
    monkeypatch.setenv("PO_VALLEY_CONFIG", str(env_file))

    assert resolve_config_path(base_dir=tmp_path) == env_file
    cfg = load_config(base_dir=tmp_path)
    assert cfg.default_location == "from_env"


def test_resolve_location_aliases_and_coords() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(path=repo_root / "config.example.yaml")

    alias_hit = resolve_location("milano_centro", cfg)
    assert alias_hit is not None
    assert alias_hit.lat == pytest.approx(45.4642)
    assert alias_hit.dpc_zone == "IM-09"

    case_hit = resolve_location("MONZA", cfg)
    assert case_hit is not None
    assert case_hit.lon == pytest.approx(9.2744)

    coord_hit = resolve_location("45.6983, 9.6773", cfg)
    assert coord_hit is not None
    assert coord_hit.lat == pytest.approx(45.6983)
    assert coord_hit.lon == pytest.approx(9.6773)
    assert coord_hit.dpc_zone is None

    assert resolve_location("Bergamo", cfg) is None
    assert resolve_location("95.0, 9.0", cfg) is None


def test_builtin_default_config_when_no_yaml_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PO_VALLEY_CONFIG", raising=False)
    assert resolve_config_path(base_dir=tmp_path) is None
    cfg = load_config(base_dir=tmp_path)
    assert cfg.default_location == "milano_centro"
    assert "milano_centro" in cfg.aliases
    assert "commute_esempio" in cfg.routes
    assert ".cache" in cfg.cache.db_path


def test_explicit_missing_po_valley_config_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "does_not_exist.yaml"
    monkeypatch.setenv("PO_VALLEY_CONFIG", str(missing))
    with pytest.raises(FileNotFoundError):
        load_config(base_dir=tmp_path)
