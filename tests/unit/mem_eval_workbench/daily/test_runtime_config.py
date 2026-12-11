"""Unit tests for centralized daily runtime configuration and scoped env overlays."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from mem_eval.common.errors import ConfigError
from mem_eval_workbench.daily.runtime_config import (
    DailyRuntimeOverrides,
    load_daily_runtime_config,
    prepend_sut_pythonpath,
    scoped_daily_env,
    with_sut_pythonpath,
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


def test_sut_pythonpath_prepends_sut_and_respects_extra_override(tmp_path: Path) -> None:
    bench = tmp_path / "bench"
    sut = bench / "env" / "sut"
    pr_sut = bench / "env" / "sut-checkouts" / "898adb5c435b"
    (pr_sut / "src").mkdir(parents=True)
    sut.mkdir(parents=True)

    joined = prepend_sut_pythonpath(pr_sut, f"/opt/extra{os.pathsep}{pr_sut.resolve()}")
    parts = joined.split(os.pathsep)
    assert parts == [str(pr_sut.resolve()), str((pr_sut / "src").resolve()), "/opt/extra"]

    cfg = load_daily_runtime_config(DailyRuntimeOverrides(bench=bench), env={})
    updates, _ = cfg.to_env_overlay(
        base_env={"PYTHONPATH": "/opt/base"},
        extra_updates={"MINI8_SUT": str(pr_sut)},
    )
    assert updates["PYTHONPATH"].split(os.pathsep)[:2] == [
        str(pr_sut.resolve()),
        str((pr_sut / "src").resolve()),
    ]
    assert updates["PYTHONPATH"].split(os.pathsep)[-1] == "/opt/base"

    child_env = with_sut_pythonpath({"MINI8_SUT": str(sut), "PYTHONPATH": "/opt/other"})
    assert child_env["PYTHONPATH"].split(os.pathsep) == [str(sut.resolve()), "/opt/other"]


def test_run_launcher_with_timebox_propagates_sut_pythonpath(tmp_path: Path, monkeypatch) -> None:
    import sys

    from mem_eval_workbench.daily.run_target_exec import run_launcher_with_timebox

    sut = tmp_path / "sut-pr576"
    sut.mkdir()
    out_file = tmp_path / "pythonpath.txt"
    monkeypatch.setenv("MINI8_SUT", str(sut))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    rc, time_boxed = run_launcher_with_timebox(
        [
            sys.executable,
            "-c",
            (
                "import os, pathlib; "
                f"pathlib.Path({str(out_file)!r}).write_text(os.environ.get('PYTHONPATH', ''))"
            ),
        ],
        tmp_path,
    )
    assert rc == 0
    assert time_boxed is False
    assert out_file.read_text(encoding="utf-8").split(os.pathsep)[0] == str(sut.resolve())
