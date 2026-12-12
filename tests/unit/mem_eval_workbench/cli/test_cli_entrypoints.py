"""Unit tests for thin CLI entrypoints: mem-eval, mem-daily, and mem-workbench."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from mem_eval.common.errors import ConfigError, ExitCode, LockConflictError
from mem_eval_workbench.cli import daily_cli, eval_cli, workbench_cli


def test_eval_cli_help_invalid_args_and_dispatch() -> None:
    assert eval_cli.main(["--help"]) == int(ExitCode.OK)
    assert eval_cli.main([]) == int(ExitCode.CONFIG_ERROR)
    assert eval_cli.main(["unknown-cmd"]) == int(ExitCode.CONFIG_ERROR)

    with patch("mem_eval.engine.workers.evalctl_commands.main", return_value=0) as mock_ctl:
        rc = eval_cli.main(["ctl", "--help"])
        assert rc == 0
        mock_ctl.assert_called_once_with(["--help"])

    with patch(
        "mem_eval.engine.cache_doctor.main",
        side_effect=LockConflictError("busy"),
    ):
        assert eval_cli.main(["cache-doctor", "scan"]) == int(ExitCode.LOCK_CONFLICT)

    with patch(
        "mem_eval.engine.workers.ir_runner.main",
        side_effect=ConfigError("bad cfg"),
    ):
        assert eval_cli.main(["ir"]) == int(ExitCode.CONFIG_ERROR)


def test_daily_cli_help_fail_fast_and_reporting_dispatch(tmp_path: Path) -> None:
    assert daily_cli.main(["--help"]) == int(ExitCode.OK)
    assert daily_cli.main([]) == int(ExitCode.CONFIG_ERROR)
    assert daily_cli.main(["prune", "--reports-root", str(tmp_path), "--keep-days", "0"]) == int(
        ExitCode.CONFIG_ERROR
    )

    with patch("mem_eval_workbench.cli.daily_cli.write_daily_trend") as mock_trend:
        rc = daily_cli.main(["trend", "--reports-root", str(tmp_path)])
        assert rc == 0
        mock_trend.assert_called_once()
        trend_arg, out_arg = mock_trend.call_args.args
        assert isinstance(trend_arg, dict)
        assert out_arg == tmp_path.resolve()

    with patch("mem_eval_workbench.cli.daily_cli.generate_daily_summary") as mock_sum:
        rc = daily_cli.main(["summary", "--date-dir", str(tmp_path)])
        assert rc == 0
        mock_sum.assert_called_once_with(tmp_path.resolve())

    with (
        patch("mem_eval_workbench.reporting.diff.diff_runs", return_value={"schema_version": 1}),
        patch("mem_eval_workbench.cli.daily_cli.write_daily_diff") as mock_diff,
    ):
        rc = daily_cli.main(
            [
                "diff",
                "--base",
                str(tmp_path / "a"),
                "--head",
                str(tmp_path / "b"),
                "--out",
                str(tmp_path / "out"),
                "--cutoff",
                "10",
            ]
        )
        assert rc == 0
        assert mock_diff.called


def test_workbench_cli_help_fail_fast_and_worker_dispatch(tmp_path: Path) -> None:
    assert workbench_cli.main(["--help"]) == int(ExitCode.OK)
    assert workbench_cli.main([]) == int(ExitCode.CONFIG_ERROR)

    # Invalid port -> exit code 2
    rc = workbench_cli.main(["serve", "--sut", str(tmp_path), "--port", "99999"])
    assert rc == int(ExitCode.CONFIG_ERROR)

    # Invalid public-origin -> exit code 2
    rc_origin = workbench_cli.main(
        ["serve", "--sut", str(tmp_path), "--public-origin", "ftp://bad"]
    )
    assert rc_origin == int(ExitCode.CONFIG_ERROR)

    # Worker subcommand dispatches to execute_task
    with patch("mem_eval_workbench.cli.workbench_cli.execute_task", return_value=0) as mock_exec:
        rc_worker = workbench_cli.main(
            [
                "worker",
                "--task-dir",
                str(tmp_path / "t1"),
                "--bench",
                str(tmp_path / "bench"),
                "--sut",
                str(tmp_path / "sut"),
            ]
        )
        assert rc_worker == 0
        assert mock_exec.called


def test_daily_cli_run_env_defaults_flags_and_packaging_checks(tmp_path: Path, monkeypatch) -> None:
    import tomllib

    bench = tmp_path / "bench"
    (bench / "reports").mkdir(parents=True)
    monkeypatch.setenv("DAILY_BENCH_ROOT", str(bench))
    monkeypatch.delenv("MINI8_REPORTS_ROOT", raising=False)
    monkeypatch.delenv("MINI8_SUT", raising=False)
    monkeypatch.delenv("MINI8_SAMPLING_CONFIG", raising=False)

    observed_env: dict[str, str] = {}

    def fake_run_suite(suite, *, options):
        for k in (
            "DAILY_BENCH_ROOT",
            "MINI8_KIT",
            "MINI8_SUT",
            "MINI8_DATA",
            "MINI8_CACHE_DIR",
            "MINI8_SAMPLING_CONFIG",
            "DAILY_AUTO_UPDATE",
        ):
            observed_env[k] = os.environ.get(k, "")
        assert options.reports_root == (bench / "reports").resolve()
        assert options.deadline_at == "07:00"
        return 0, {}

    with patch("mem_eval_workbench.daily.runner.run_daily_suite", side_effect=fake_run_suite):
        rc = daily_cli.main(
            ["run", "--sampling-preset", "smoke_8", "--deadline-at", "07:00", "--no-auto-update"]
        )
    assert rc == 0
    assert observed_env["DAILY_BENCH_ROOT"] == str(bench.resolve())
    assert observed_env["MINI8_SUT"] == str((bench / "env" / "sut").resolve())
    assert observed_env["MINI8_DATA"] == str((bench / "datasets").resolve())
    assert observed_env["MINI8_CACHE_DIR"] == str((bench / "cache").resolve())
    assert observed_env["MINI8_SAMPLING_CONFIG"].endswith("configs/sampling/sampling.yml")
    assert observed_env["DAILY_AUTO_UPDATE"] == "false"

    # Verify R5 pyproject package-data & systemd unit flags
    repo_root = Path(__file__).resolve().parents[4]
    pyproj = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    fe_data = pyproj["tool"]["setuptools"]["package-data"]["mem_eval_workbench.frontend"]
    assert "explorer/js/*.js" in fe_data
    assert "explorer/styles/*.css" in fe_data

    unit_text = (repo_root / "deploy" / "systemd" / "mem-eval-workbench.service").read_text(
        encoding="utf-8"
    )
    assert "--bench" in unit_text
    assert "--sut" in unit_text
    assert "--daily-reports" in unit_text
    assert "UMask=0022" in unit_text
    assert "--no-scheduler" not in unit_text


def test_daily_cli_run_scopes_env_overrides_across_consecutive_calls(
    tmp_path: Path, monkeypatch
) -> None:
    bench = tmp_path / "bench"
    (bench / "reports").mkdir(parents=True)
    monkeypatch.setenv("DAILY_BENCH_ROOT", str(bench))
    monkeypatch.delenv("MINI8_SAMPLING_CONFIG", raising=False)
    monkeypatch.delenv("DAILY_AUTO_UPDATE", raising=False)

    seen_sampling_paths: list[str] = []
    seen_env_sampling: list[str] = []

    def fake_run_suite(suite, *, options):
        del options
        seen_sampling_paths.append(str(suite.targets[0].sampling_config))
        seen_env_sampling.append(os.environ.get("MINI8_SAMPLING_CONFIG", ""))
        return 0, {}

    with patch("mem_eval_workbench.daily.runner.run_daily_suite", side_effect=fake_run_suite):
        rc1 = daily_cli.main(["run", "--sampling-preset", "mini", "--no-auto-update"])
        assert rc1 == 0
        # First call must NOT leak overrides into process-level os.environ.
        assert "MINI8_SAMPLING_CONFIG" not in os.environ
        assert "DAILY_AUTO_UPDATE" not in os.environ

        # Second call with from_config must use suite YAML default, not call #1's mini preset.
        rc2 = daily_cli.main(["run", "--sampling-preset", "from_config"])
        assert rc2 == 0
        assert "MINI8_SAMPLING_CONFIG" not in os.environ

        # Even if caller pre-set MINI8_SAMPLING_CONFIG, from_config clears it for that call
        # and restores the original env value afterwards.
        monkeypatch.setenv("MINI8_SAMPLING_CONFIG", "/tmp/outer-override.yml")
        rc3 = daily_cli.main(["run", "--sampling-preset", "from_config"])
        assert rc3 == 0
        assert os.environ["MINI8_SAMPLING_CONFIG"] == "/tmp/outer-override.yml"

    assert seen_sampling_paths[0].endswith("configs/sampling/sampling.yml")
    assert seen_env_sampling[0].endswith("configs/sampling/sampling.yml")
    assert not seen_sampling_paths[1].endswith("configs/sampling/sampling.yml")
    assert seen_env_sampling[1] == ""
    assert not seen_sampling_paths[2].endswith("configs/sampling/sampling.yml")
    assert seen_env_sampling[2] == ""


def test_daily_cli_run_loads_bench_local_env_defaults_without_leaking(
    tmp_path: Path, monkeypatch
) -> None:
    bench = tmp_path / "bench"
    (bench / "reports").mkdir(parents=True)
    (bench / "local.env").write_text(
        "\n".join(
            [
                'export MINI8_BACKEND_MODE="${MINI8_BACKEND_MODE:-ephemeral-docker}"',
                'export MINI8_BACKEND_IMAGE="${MINI8_BACKEND_IMAGE:-mem-eval-backends:latest}"',
                'export DAILY_DEADLINE_AT="08:00"',
                'export DAILY_BENCH_ROOT="/should/not/override"',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("MINI8_BACKEND_MODE", raising=False)
    monkeypatch.delenv("MINI8_BACKEND_IMAGE", raising=False)
    monkeypatch.setenv("DAILY_DEADLINE_AT", "")

    observed: dict[str, str] = {}

    def fake_run_suite(suite, *, options):
        del suite, options
        for key in (
            "MINI8_BACKEND_MODE",
            "MINI8_BACKEND_IMAGE",
            "DAILY_DEADLINE_AT",
            "DAILY_BENCH_ROOT",
        ):
            observed[key] = os.environ.get(key, "<missing>")
        return 0, {}

    with patch("mem_eval_workbench.daily.runner.run_daily_suite", side_effect=fake_run_suite):
        rc = daily_cli.main(["run", "--bench", str(bench), "--sampling-preset", "smoke_8"])

    assert rc == 0
    assert observed["MINI8_BACKEND_MODE"] == "ephemeral-docker"
    assert observed["MINI8_BACKEND_IMAGE"] == "mem-eval-backends:latest"
    assert observed["DAILY_DEADLINE_AT"] == ""
    assert observed["DAILY_BENCH_ROOT"] == str(bench.resolve())
    assert "MINI8_BACKEND_MODE" not in os.environ
    assert "MINI8_BACKEND_IMAGE" not in os.environ
