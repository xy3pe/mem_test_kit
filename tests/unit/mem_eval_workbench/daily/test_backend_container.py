"""Unit tests for ephemeral per-run 3-in-1 Docker backend container management."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from mem_eval_workbench.daily import backend_container


def _make_standard_docker_fake(
    calls: list[list[str]],
    *,
    port_map: dict[str, str],
    cid: str = "cid-123",
    bridge_ip: str = "",
):
    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        sub = cmd[1]
        if sub == "ps":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if sub == "run":
            return subprocess.CompletedProcess(cmd, 0, f"{cid}\n", "")
        if sub == "inspect":
            if bridge_ip and "IPAddress" in " ".join(cmd):
                return subprocess.CompletedProcess(cmd, 0, f"{bridge_ip} \n", "")
            return subprocess.CompletedProcess(cmd, 0, "running healthy\n", "")
        if sub == "port":
            return subprocess.CompletedProcess(cmd, 0, port_map[cmd[3]], "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    return fake_run


class BackendContainerTests(unittest.TestCase):
    """Tests for ``ephemeral_backend`` lifecycle, cleanup, direct-IP, and ES watermarks."""

    def test_ephemeral_backend_default_cleans_container_and_volume_on_exception(self) -> None:
        calls: list[list[str]] = []
        fake_run = _make_standard_docker_fake(
            calls,
            port_map={
                "6379/tcp": "127.0.0.1:41001\n",
                "9200/tcp": "127.0.0.1:41002\n",
                "19530/tcp": "127.0.0.1:41003\n",
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run1"
            run_dir.mkdir()
            with (
                mock.patch.object(subprocess, "run", side_effect=fake_run),
                mock.patch.object(backend_container, "_configure_es_disk_watermarks"),
                self.assertRaises(RuntimeError),
                backend_container.ephemeral_backend(
                    run_dir,
                    target_id="agent_memory__baseline_top50",
                    image="mem-eval-backends:latest",
                    keep_data=False,
                    poll_interval=0.01,
                    direct_ip="0",
                ) as ep,
            ):
                self.assertEqual(ep.redis_port, 41001)
                self.assertEqual(ep.es_port, 41002)
                self.assertEqual(ep.milvus_port, 41003)
                overrides = ep.env_overrides()
                self.assertEqual(overrides["REDIS_PORT"], "41001")
                self.assertEqual(overrides["ES_HOSTS"], "http://127.0.0.1:41002")
                self.assertEqual(overrides["MILVUS_LOW"], "http://127.0.0.1:41003")
                self.assertEqual(overrides["MINI8_BACKEND_MODE"], "external")
                self.assertIsNone(ep.data_dir)
                self.assertIsNotNone(ep.volume_name)
                self.assertTrue(str(ep.volume_name).startswith("mem-eval-vol-"))
                self.assertFalse((run_dir / ".backend-tmp").exists())
                raise RuntimeError("boom during eval")

            run_calls = [c for c in calls if len(c) >= 2 and c[1] == "run"]
            self.assertEqual(len(run_calls), 1)
            self.assertTrue(any("type=volume,source=mem-eval-vol-" in arg for arg in run_calls[0]))
            rm_calls = [c for c in calls if len(c) >= 3 and c[1] == "rm" and "-fv" in c]
            self.assertEqual(len(rm_calls), 1)
            vol_rm_calls = [c for c in calls if len(c) >= 4 and c[1] == "volume" and c[2] == "rm"]
            self.assertEqual(len(vol_rm_calls), 1)
            self.assertFalse(any(c[1] == "exec" for c in calls))

    def test_ephemeral_backend_keep_data_flushes_and_preserves_dir(self) -> None:
        calls: list[list[str]] = []
        fake_run = _make_standard_docker_fake(
            calls,
            port_map={
                "6379/tcp": "127.0.0.1:42001\n",
                "9200/tcp": "127.0.0.1:42002\n",
                "19530/tcp": "127.0.0.1:42003\n",
            },
            cid="cid-keep",
        )
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run_keep"
            run_dir.mkdir()
            with (
                mock.patch.object(subprocess, "run", side_effect=fake_run),
                mock.patch.object(backend_container, "_configure_es_disk_watermarks"),
                backend_container.ephemeral_backend(
                    run_dir,
                    target_id="agent_memory__baseline_top50",
                    keep_data=True,
                    poll_interval=0.01,
                    direct_ip="0",
                ) as ep,
            ):
                self.assertEqual(ep.data_dir, (run_dir / "backend-data").resolve())

            self.assertTrue((run_dir / "backend-data").is_dir())
            self.assertTrue(any(c[1] == "exec" and "flush" in c for c in calls))
            self.assertTrue(any(c[1] == "stop" for c in calls))
            self.assertTrue(any(c[1] == "rm" for c in calls))

    def test_cleanup_orphaned_containers_removes_dead_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orphan_tmp = Path(tmp) / ".backend-tmp"
            orphan_tmp.mkdir()
            live_tmp = Path(tmp) / "live" / ".backend-tmp"
            live_tmp.mkdir(parents=True)
            removed_cids: list[str] = []
            removed_vols: list[str] = []

            def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                sub = cmd[1]
                if sub == "ps":
                    return subprocess.CompletedProcess(cmd, 0, "cid-dead\ncid-live\n", "")
                if sub == "inspect":
                    cid = cmd[-1]
                    if cid == "cid-dead":
                        return subprocess.CompletedProcess(
                            cmd, 0, f"99999999|{orphan_tmp}|false|mem-eval-vol-dead\n", ""
                        )
                    return subprocess.CompletedProcess(
                        cmd, 0, f"{os.getpid()}|{live_tmp}|false|mem-eval-vol-live\n", ""
                    )
                if sub == "rm":
                    removed_cids.append(cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if sub == "volume" and len(cmd) >= 4 and cmd[2] == "rm":
                    removed_vols.append(cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch.object(subprocess, "run", side_effect=fake_run):
                removed = backend_container.cleanup_orphaned_containers()

            self.assertEqual(removed, ["cid-dead"])
            self.assertEqual(removed_cids, ["cid-dead"])
            self.assertEqual(removed_vols, ["mem-eval-vol-dead"])
            self.assertFalse(orphan_tmp.exists())
            self.assertTrue(live_tmp.is_dir())

    def test_check_ephemeral_docker_ready_reports_missing_image(self) -> None:
        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[1] == "info":
                return subprocess.CompletedProcess(cmd, 0, "ok", "")
            return subprocess.CompletedProcess(cmd, 1, "", "No such image")

        with mock.patch.object(subprocess, "run", side_effect=fake_run):
            ok, detail = backend_container.check_ephemeral_docker_ready(
                image="mem-eval-backends:latest"
            )
        self.assertFalse(ok)
        self.assertIn("docker build", detail)

    def test_forwards_optional_redis_es_io_and_milvus_timetick_envs(self) -> None:
        docker_cmds: list[list[str]] = []
        fake_run = _make_standard_docker_fake(
            docker_cmds,
            port_map={
                "6379/tcp": "127.0.0.1:19991\n",
                "9200/tcp": "127.0.0.1:19992\n",
                "19530/tcp": "127.0.0.1:19993\n",
            },
            cid="cid-io",
        )
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(subprocess, "run", side_effect=fake_run),
            mock.patch.object(backend_container, "_configure_es_disk_watermarks"),
            mock.patch.dict(
                os.environ,
                {
                    "MINI8_BACKEND_REDIS_APPENDONLY": "yes",
                    "MINI8_BACKEND_ES_ALLOW_MMAP": "true",
                    "MINI8_BACKEND_MILVUS_TIMETICK_MS": "25",
                },
                clear=False,
            ),
        ):
            with backend_container.ephemeral_backend(
                Path(tmp), target_id="io_env_check", direct_ip="0"
            ):
                pass
            with backend_container.ephemeral_backend(
                Path(tmp),
                target_id="tt_default",
                milvus_timetick_ms="default",
                direct_ip="0",
            ):
                pass

        runs = [c for c in docker_cmds if len(c) > 1 and c[1] == "run"]
        self.assertEqual(len(runs), 2)
        self.assertIn("REDIS_APPENDONLY=yes", runs[0])
        self.assertIn("ES_ALLOW_MMAP=true", runs[0])
        self.assertIn("PROXY_TIMETICKINTERVAL=25", runs[0])
        self.assertFalse(any(a.startswith("PROXY_TIMETICKINTERVAL=") for a in runs[1]))

        resolve_tt = backend_container._resolve_milvus_timetick_ms  # pylint: disable=protected-access
        self.assertIsNone(resolve_tt(""))
        self.assertIsNone(resolve_tt("0"))
        self.assertIsNone(resolve_tt("DEFAULT"))
        self.assertEqual(resolve_tt(30), 30)
        for bad in (True, False, -1, 5, 5001, "9", "abc", "5\uff10"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                resolve_tt(bad)  # type: ignore[arg-type]

    def test_linux_direct_ip_and_fallback_when_unreachable(self) -> None:
        docker_cmds: list[list[str]] = []
        fake_run = _make_standard_docker_fake(
            docker_cmds,
            port_map={
                "6379/tcp": "127.0.0.1:41001\n",
                "9200/tcp": "127.0.0.1:41002\n",
                "19530/tcp": "127.0.0.1:41003\n",
            },
            cid="cid-dip",
            bridge_ip="172.17.0.4",
        )
        with tempfile.TemporaryDirectory() as tmp:
            seed_dir = Path(tmp) / ".reused-backend-data"
            (seed_dir / "redis").mkdir(parents=True)
            (seed_dir / "redis" / "dump.rdb").write_bytes(b"seed")
            with (
                mock.patch.object(subprocess, "run", side_effect=fake_run),
                mock.patch.object(backend_container, "_should_use_direct_ip", return_value=True),
                mock.patch.object(backend_container, "_tcp_reachable", return_value=True),
                mock.patch.object(backend_container, "_configure_es_disk_watermarks"),
                backend_container.ephemeral_backend(
                    Path(tmp),
                    target_id="dip_ok",
                    keep_data=False,
                    seed_data_dir=seed_dir,
                    direct_ip="1",
                ) as ep,
            ):
                self.assertEqual(ep.host, "172.17.0.4")
                self.assertEqual(ep.redis_port, 6379)
                self.assertEqual(ep.es_port, 9200)
                self.assertEqual(ep.milvus_port, 19530)
            self.assertFalse(seed_dir.exists())
            run_cmd = next(c for c in docker_cmds if len(c) > 1 and c[1] == "run")
            self.assertNotIn("-p", run_cmd)

            docker_cmds.clear()
            with (
                mock.patch.object(subprocess, "run", side_effect=fake_run),
                mock.patch.object(backend_container, "_should_use_direct_ip", return_value=True),
                mock.patch.object(backend_container, "_tcp_reachable", return_value=False),
                mock.patch.object(backend_container, "_configure_es_disk_watermarks"),
                backend_container.ephemeral_backend(
                    Path(tmp), target_id="dip_fallback", keep_data=False, direct_ip="1"
                ) as ep_fb,
            ):
                self.assertEqual(ep_fb.host, "127.0.0.1")
                self.assertEqual(ep_fb.redis_port, 41001)
            run_cmds = [c for c in docker_cmds if len(c) > 1 and c[1] == "run"]
            self.assertEqual(len(run_cmds), 2)
            self.assertNotIn("-p", run_cmds[0])
            self.assertIn("-p", run_cmds[1])

    def test_configure_es_disk_watermarks_puts_absolute_thresholds(self) -> None:
        captured: list[urllib.request.Request] = []

        class _FakeResp:
            status = 200

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_args: object) -> bool:
                return False

        def fake_urlopen(req: urllib.request.Request, timeout: float = 5.0) -> _FakeResp:
            _ = timeout
            captured.append(req)
            return _FakeResp()

        with mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
            ok = backend_container._configure_es_disk_watermarks(  # pylint: disable=protected-access
                "127.0.0.1", 41002
            )
        self.assertTrue(ok)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].get_method(), "PUT")
        body = json.loads((captured[0].data or b"{}").decode("utf-8"))
        self.assertEqual(body["transient"]["cluster.routing.allocation.disk.watermark.low"], "4gb")

    def test_bind_mount_root_is_traversable_under_strict_umask(self) -> None:
        observed_modes: list[int] = []

        def fake_run(
            cmd: list[str],
            *,
            capture_output: bool = False,
            text: bool = False,
            check: bool = False,
            timeout: float | None = None,
        ) -> subprocess.CompletedProcess[str]:
            _ = (capture_output, text, check, timeout)
            sub = cmd[1]
            if sub == "ps":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if sub == "run":
                for arg in cmd:
                    if arg.startswith("type=bind,source=") and arg.endswith(",target=/bench-data"):
                        src = Path(arg.split("source=", 1)[1].split(",target=", 1)[0])
                        observed_modes.append(stat.S_IMODE(src.stat().st_mode))
                return subprocess.CompletedProcess(cmd, 0, "cid-perm\n", "")
            if sub == "inspect":
                return subprocess.CompletedProcess(cmd, 0, "running healthy\n", "")
            if sub == "port":
                ports = {
                    "6379/tcp": "127.0.0.1:43001\n",
                    "9200/tcp": "127.0.0.1:43002\n",
                    "19530/tcp": "127.0.0.1:43003\n",
                }
                return subprocess.CompletedProcess(cmd, 0, ports[cmd[3]], "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        old_umask = os.umask(0o077)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                run_dir = Path(tmp) / "run_strict"
                run_dir.mkdir()
                staging_dir = run_dir / ".history-snapshot-staging"
                seed_dir = run_dir / ".reused-backend-data"
                with (
                    mock.patch.object(subprocess, "run", side_effect=fake_run),
                    mock.patch.object(
                        backend_container, "_configure_es_disk_watermarks", return_value=True
                    ),
                    mock.patch.dict(os.environ, {"MINI8_BACKEND_DIRECT_IP": "0"}),
                ):
                    with backend_container.ephemeral_backend(
                        run_dir, target_id="keep", keep_data=True
                    ):
                        pass
                    with backend_container.ephemeral_backend(
                        run_dir,
                        target_id="stage",
                        keep_data=True,
                        data_dir_override=staging_dir,
                    ):
                        pass
                    with backend_container.ephemeral_backend(
                        run_dir, target_id="seed", seed_data_dir=seed_dir
                    ):
                        pass
                self.assertEqual(observed_modes, [0o755, 0o755, 0o755])
        finally:
            os.umask(old_umask)
        entrypoint = (
            Path(__file__).resolve().parents[4] / "deploy" / "backend" / "entrypoint.sh"
        ).read_text(encoding="utf-8")
        self.assertIn("chmod 0755 /bench-data", entrypoint)


if __name__ == "__main__":
    unittest.main()
