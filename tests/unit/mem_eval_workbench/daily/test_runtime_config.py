"""Unit tests for centralized daily runtime configuration and scoped env overlays."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from mem_eval.common.errors import ConfigError
from mem_eval_workbench.daily.runtime_config import (
    DailyRuntimeOverrides,
    load_daily_runtime_config,
    scoped_daily_env,
)


def test_load_daily_runtime_config_precedence_and_env_overlay(tmp_path: Path) -> None:
    bench = tmp_path / "bench"
    kit = tmp_path / "kit"
    env = {
        "DAILY_BENCH_ROOT": str(bench),
        "MINI8_KIT": str(kit),
        "MINI8_DATA": str(tmp_path / "custom-data"),
    }
    cfg = load_daily_runtime_config(
        DailyRuntimeOverrides(
            sampling_preset="smoke_8",
            deadline_at="07:30",
            no_auto_update=True,
        ),
        env=env,
    )
    assert cfg.bench_root == bench.resolve()
    assert cfg.kit_root == kit.resolve()
    assert cfg.reports_root == (bench / "reports").resolve()
    assert cfg.sut_root == (bench / "env" / "sut").resolve()
    assert cfg.data_dir == (tmp_path / "custom-data").resolve()
    assert cfg.sampling_config == (kit / "configs" / "sampling" / "sampling.yml").resolve()
    assert cfg.clear_sampling_override is False
    assert cfg.deadline_at == "07:30"
    assert cfg.auto_update is False

    updates, unset = cfg.to_env_overlay(base_env=env)
    assert updates["MINI8_KIT"] == str(kit.resolve())
    assert updates["MINI8_DATA"] == str((tmp_path / "custom-data").resolve())
    assert updates["MINI8_WORK"] == str((bench / "env").resolve())
    assert updates["MINI8_CACHE_DIR"] == str((bench / "cache").resolve())
    assert updates["DAILY_AUTO_UPDATE"] == "false"
    assert updates["MINI8_SAMPLING_CONFIG"].endswith("configs/sampling/sampling.yml")
    assert unset == ()


def test_to_env_overlay_resolves_relative_data_work_cache_paths_and_restores(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DAILY_BENCH_ROOT", "./bench")
    monkeypatch.setenv("MINI8_DATA", "./rel-data")
    monkeypatch.setenv("MINI8_WORK", "./rel-work")
    monkeypatch.setenv("MINI8_CACHE_DIR", "./rel-cache")

    cfg = load_daily_runtime_config()
    updates, unset = cfg.to_env_overlay()
    assert updates["MINI8_DATA"] == str((tmp_path / "rel-data").resolve())
    assert updates["MINI8_WORK"] == str((tmp_path / "rel-work").resolve())
    assert updates["MINI8_CACHE_DIR"] == str((tmp_path / "rel-cache").resolve())
    assert unset == ()

    with scoped_daily_env(updates, unset=unset):
        assert Path(os.environ["MINI8_DATA"]).is_absolute()
        assert Path(os.environ["MINI8_WORK"]).is_absolute()
        assert Path(os.environ["MINI8_CACHE_DIR"]).is_absolute()

    assert os.environ["MINI8_DATA"] == "./rel-data"
    assert os.environ["MINI8_WORK"] == "./rel-work"
    assert os.environ["MINI8_CACHE_DIR"] == "./rel-cache"


def test_load_daily_runtime_config_validates_inputs(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="DAILY_BENCH_ROOT"):
        load_daily_runtime_config(env={})

    with pytest.raises(ConfigError, match="不支持的采样档位"):
        load_daily_runtime_config(
            DailyRuntimeOverrides(bench=tmp_path, sampling_preset="unknown_preset"),
            env={},
        )

    with pytest.raises(ConfigError, match="HH:MM"):
        load_daily_runtime_config(
            DailyRuntimeOverrides(bench=tmp_path, deadline_at="25:99"),
            env={},
        )

    with pytest.raises(ConfigError, match="MINI8_ALLOW_LOCAL_SUT"):
        load_daily_runtime_config(
            DailyRuntimeOverrides(bench=tmp_path),
            env={"MINI8_ALLOW_LOCAL_SUT": "maybe"},
        )


def test_scoped_daily_env_restores_on_exit_and_exception(monkeypatch) -> None:
    monkeypatch.setenv("MINI8_SAMPLING_CONFIG", "/orig/sampling.yml")
    monkeypatch.delenv("MINI8_KIT", raising=False)

    with scoped_daily_env({"MINI8_KIT": "/tmp/kit"}, unset=("MINI8_SAMPLING_CONFIG",)):
        assert os.environ["MINI8_KIT"] == "/tmp/kit"
        assert "MINI8_SAMPLING_CONFIG" not in os.environ

    assert os.environ["MINI8_SAMPLING_CONFIG"] == "/orig/sampling.yml"
    assert "MINI8_KIT" not in os.environ

    with pytest.raises(RuntimeError, match="boom"), scoped_daily_env({"MINI8_KIT": "/tmp/kit2"}):
        assert os.environ["MINI8_KIT"] == "/tmp/kit2"
        raise RuntimeError("boom")

    assert "MINI8_KIT" not in os.environ
