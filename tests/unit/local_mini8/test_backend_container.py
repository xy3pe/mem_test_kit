"""Unit tests for ephemeral per-run 3-in-1 Docker backend container management."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
MINI8_DIR = REPO_ROOT / "local-mini8"
if str(MINI8_DIR) not in sys.path:
    sys.path.insert(0, str(MINI8_DIR))

import backend_container  # noqa: E402


class BackendContainerTests(unittest.TestCase):
    def test_ephemeral_backend_default_cleans_container_and_tmp_dir_even_on_exception(
        self,
    ) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, *, capture_output, text, check, timeout):
            calls.append(list(cmd))
            sub = cmd[1]
            if sub == "ps":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if sub == "run":
                return subprocess.CompletedProcess(cmd, 0, "cid-123\n", "")
            if sub == "inspect":
                return subprocess.CompletedProcess(cmd, 0, "running healthy\n", "")
            if sub == "port":
                port_map = {
                    "6379/tcp": "127.0.0.1:41001\n",
                    "9200/tcp": "127.0.0.1:41002\n",
                    "19530/tcp": "127.0.0.1:41003\n",
                }
                return subprocess.CompletedProcess(cmd, 0, port_map[cmd[3]], "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run1"
            run_dir.mkdir()
            with mock.patch.object(subprocess, "run", side_effect=fake_run):
                with self.assertRaises(RuntimeError):
                    with backend_container.ephemeral_backend(
                        run_dir,
                        target_id="agent_memory__baseline_top50",
                        image="agent-memory-daily-backends:v2",
                        keep_data=False,
                        poll_interval=0.01,
                    ) as ep:
                        self.assertEqual(ep.redis_port, 41001)
                        self.assertEqual(ep.es_port, 41002)
                        self.assertEqual(ep.milvus_port, 41003)
                        overrides = ep.env_overrides()
                        self.assertEqual(overrides["REDIS_PORT"], "41001")
                        self.assertEqual(overrides["ES_HOSTS"], "http://127.0.0.1:41002")
                        self.assertEqual(overrides["MILVUS_LOW"], "http://127.0.0.1:41003")
                        self.assertEqual(overrides["MILVUS_HIGH"], "http://127.0.0.1:41003")
                        self.assertEqual(overrides["MINI8_BACKEND_MODE"], "external")
                        self.assertIsNone(ep.data_dir)
                        self.assertIsNotNone(ep.volume_name)
                        assert ep.volume_name is not None
                        self.assertTrue(ep.volume_name.startswith("mem2-vol-"))
                        self.assertFalse((run_dir / ".backend-tmp").exists())
                        raise RuntimeError("boom during eval")

            run_calls = [c for c in calls if len(c) >= 2 and c[1] == "run"]
            self.assertEqual(len(run_calls), 1)
            self.assertTrue(
                any("type=volume,source=mem2-vol-" in arg for arg in run_calls[0]),
                f"Expected Docker named volume mount in {run_calls[0]}",
            )
            rm_calls = [c for c in calls if len(c) >= 3 and c[1] == "rm" and "-fv" in c]
            self.assertEqual(len(rm_calls), 1)
            vol_rm_calls = [
                c for c in calls if len(c) >= 4 and c[1] == "volume" and c[2] == "rm"
            ]
            self.assertEqual(len(vol_rm_calls), 1)
            self.assertFalse(any(c[1] == "exec" for c in calls))

    def test_ephemeral_backend_keep_data_flushes_and_preserves_dir(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd, *, capture_output, text, check, timeout):
            calls.append(list(cmd))
            sub = cmd[1]
            if sub == "ps":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if sub == "run":
                return subprocess.CompletedProcess(cmd, 0, "cid-keep\n", "")
            if sub == "inspect":
                return subprocess.CompletedProcess(cmd, 0, "running healthy\n", "")
            if sub == "port":
                port_map = {
                    "6379/tcp": "127.0.0.1:42001\n",
                    "9200/tcp": "127.0.0.1:42002\n",
                    "19530/tcp": "127.0.0.1:42003\n",
                }
                return subprocess.CompletedProcess(cmd, 0, port_map[cmd[3]], "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run_keep"
            run_dir.mkdir()
            with mock.patch.object(subprocess, "run", side_effect=fake_run):
                with backend_container.ephemeral_backend(
                    run_dir,
                    target_id="agent_memory__baseline_top50",
                    keep_data=True,
                    poll_interval=0.01,
                ) as ep:
                    self.assertEqual(ep.data_dir, (run_dir / "backend-data").resolve())

            self.assertTrue((run_dir / "backend-data").is_dir())
            self.assertTrue(
                any(c[1] == "exec" and "flush" in c for c in calls),
                "keep_data=True must invoke bench-services flush",
            )
            self.assertTrue(any(c[1] == "stop" for c in calls))
            self.assertTrue(any(c[1] == "rm" for c in calls))

    def test_cleanup_orphan_containers_removes_dead_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            orphan_tmp = Path(tmp) / ".backend-tmp"
            orphan_tmp.mkdir()
            live_tmp = Path(tmp) / "live" / ".backend-tmp"
            live_tmp.mkdir(parents=True)
            removed_cids: list[str] = []
            removed_vols: list[str] = []

            def fake_run(cmd, *, capture_output, text, check, timeout):
                sub = cmd[1]
                if sub == "ps":
                    return subprocess.CompletedProcess(cmd, 0, "cid-dead\ncid-live\n", "")
                if sub == "inspect":
                    cid = cmd[-1]
                    if cid == "cid-dead":
                        return subprocess.CompletedProcess(
                            cmd, 0, f"99999999|{orphan_tmp}|false|mem2-vol-dead\n", ""
                        )
                    return subprocess.CompletedProcess(
                        cmd, 0, f"{os.getpid()}|{live_tmp}|false|mem2-vol-live\n", ""
                    )
                if sub == "rm":
                    removed_cids.append(cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if sub == "volume" and len(cmd) >= 4 and cmd[2] == "rm":
                    removed_vols.append(cmd[-1])
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            with mock.patch.object(subprocess, "run", side_effect=fake_run):
                removed = backend_container.cleanup_orphan_containers()

            self.assertEqual(removed, ["cid-dead"])
            self.assertEqual(removed_cids, ["cid-dead"])
            self.assertEqual(removed_vols, ["mem2-vol-dead"])
            self.assertFalse(orphan_tmp.exists())
            self.assertTrue(live_tmp.is_dir())

    def test_check_ephemeral_docker_ready_reports_missing_image(self) -> None:
        def fake_run(cmd, *, capture_output, text, check, timeout):
            if cmd[1] == "info":
                return subprocess.CompletedProcess(cmd, 0, "ok", "")
            return subprocess.CompletedProcess(cmd, 1, "", "No such image")

        with mock.patch.object(subprocess, "run", side_effect=fake_run):
            ok, detail = backend_container.check_ephemeral_docker_ready(
                image="agent-memory-daily-backends:v2"
            )
        self.assertFalse(ok)
        self.assertIn("docker build", detail)

    def test_entrypoint_sh_is_multiarch_and_has_flush(self) -> None:
        text = (MINI8_DIR / "backend" / "entrypoint.sh").read_text(encoding="utf-8")
        self.assertNotIn("ld-musl-aarch64.so.1", text)
        self.assertIn("ld-musl-*.so.1", text)
        self.assertIn("== flush", text)
        self.assertIn('redis_appendonly="${REDIS_APPENDONLY:-no}"', text)
        self.assertIn('--save "" --appendonly "$redis_appendonly"', text)
        self.assertIn('es_allow_mmap="${ES_ALLOW_MMAP:-auto}"', text)
        self.assertIn("max_map_count >= 262144", text)
        self.assertIn('-Enode.store.allow_mmap="$es_allow_mmap"', text)

    def test_ephemeral_backend_forwards_optional_redis_and_es_io_envs(self) -> None:
        docker_cmds: list[list[str]] = []

        def fake_run(cmd, *, capture_output, text, check, timeout):
            docker_cmds.append(list(cmd))
            if cmd[1] == "ps":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[1] == "run":
                return subprocess.CompletedProcess(cmd, 0, "cid-io\n", "")
            if cmd[1] == "inspect":
                return subprocess.CompletedProcess(cmd, 0, "running healthy\n", "")
            if cmd[1] == "port":
                return subprocess.CompletedProcess(cmd, 0, "127.0.0.1:19999\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(subprocess, "run", side_effect=fake_run):
                with mock.patch.dict(
                    os.environ,
                    {
                        "MINI8_BACKEND_REDIS_APPENDONLY": "yes",
                        "MINI8_BACKEND_ES_ALLOW_MMAP": "true",
                    },
                    clear=False,
                ):
                    with backend_container.ephemeral_backend(
                        Path(tmp), target_id="io_env_check", keep_data=False
                    ):
                        pass

        run_cmd = next(c for c in docker_cmds if len(c) > 1 and c[1] == "run")
        self.assertIn("REDIS_APPENDONLY=yes", run_cmd)
        self.assertIn("ES_ALLOW_MMAP=true", run_cmd)
        self.assertIn("PROXY_TIMETICKINTERVAL=50", run_cmd)

    def test_milvus_timetick_override_validation_and_disable(self) -> None:
        docker_cmds: list[list[str]] = []

        def fake_run(cmd, *, capture_output, text, check, timeout):
            docker_cmds.append(list(cmd))
            if cmd[1] == "ps":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[1] == "run":
                return subprocess.CompletedProcess(cmd, 0, "cid-tt\n", "")
            if cmd[1] == "inspect":
                return subprocess.CompletedProcess(cmd, 0, "running healthy\n", "")
            if cmd[1] == "port":
                return subprocess.CompletedProcess(cmd, 0, "127.0.0.1:19998\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(subprocess, "run", side_effect=fake_run):
                with mock.patch.dict(
                    os.environ, {"MINI8_BACKEND_MILVUS_TIMETICK_MS": "25"}, clear=False
                ):
                    with backend_container.ephemeral_backend(
                        Path(tmp), target_id="tt_env", keep_data=False
                    ):
                        pass
                with backend_container.ephemeral_backend(
                    Path(tmp),
                    target_id="tt_default",
                    keep_data=False,
                    milvus_timetick_ms="default",
                ):
                    pass

        runs = [c for c in docker_cmds if len(c) > 1 and c[1] == "run"]
        self.assertEqual(len(runs), 2)
        self.assertIn("PROXY_TIMETICKINTERVAL=25", runs[0])
        self.assertFalse(any(a.startswith("PROXY_TIMETICKINTERVAL=") for a in runs[1]))

        self.assertIsNone(backend_container._resolve_milvus_timetick_ms(""))
        self.assertIsNone(backend_container._resolve_milvus_timetick_ms("0"))
        self.assertIsNone(backend_container._resolve_milvus_timetick_ms("DEFAULT"))
        self.assertEqual(backend_container._resolve_milvus_timetick_ms(30), 30)
        for bad in (True, False, -1, 5, 5001, "9", "abc", "5\uff10"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                backend_container._resolve_milvus_timetick_ms(bad)  # type: ignore[arg-type]

    def test_linux_direct_ip_omits_port_publish_and_falls_back_when_unreachable(self) -> None:
        docker_cmds: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            docker_cmds.append(list(cmd))
            if cmd[1] == "ps":
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[1] == "run":
                return subprocess.CompletedProcess(cmd, 0, "cid-dip\n", "")
            if cmd[1] == "inspect":
                if "IPAddress" in " ".join(cmd):
                    return subprocess.CompletedProcess(cmd, 0, "172.17.0.4 \n", "")
                return subprocess.CompletedProcess(cmd, 0, "running healthy\n", "")
            if cmd[1] == "port":
                port_map = {"6379/tcp": "127.0.0.1:41001", "9200/tcp": "127.0.0.1:41002", "19530/tcp": "127.0.0.1:41003"}
                return subprocess.CompletedProcess(cmd, 0, port_map[cmd[3]] + "\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with tempfile.TemporaryDirectory() as tmp:
            seed_dir = Path(tmp) / ".reused-backend-data"
            (seed_dir / "redis").mkdir(parents=True)
            (seed_dir / "redis" / "dump.rdb").write_bytes(b"seed")
            with (
                mock.patch.object(subprocess, "run", side_effect=fake_run),
                mock.patch.object(backend_container, "_should_use_direct_ip", return_value=True),
                mock.patch.object(backend_container, "_tcp_reachable", return_value=True),
            ):
                with backend_container.ephemeral_backend(
                    Path(tmp),
                    target_id="dip_ok",
                    keep_data=False,
                    seed_data_dir=seed_dir,
                    direct_ip="1",
                ) as ep:
                    self.assertEqual(ep.host, "172.17.0.4")
                    self.assertEqual(ep.redis_port, 6379)
                    self.assertEqual(ep.es_port, 9200)
                    self.assertEqual(ep.milvus_port, 19530)
                    env = ep.env_overrides()
                    self.assertEqual(env["REDIS_HOST"], "172.17.0.4")
                    self.assertEqual(env["ES_URL"], "http://172.17.0.4:9200")
                    self.assertEqual(env["MILVUS_LOW"], "http://172.17.0.4:19530")
            # seed_data_dir must be cleaned up on exit when keep_data=False.
            self.assertFalse(seed_dir.exists())
            run_cmd = next(c for c in docker_cmds if len(c) > 1 and c[1] == "run")
            self.assertNotIn("-p", run_cmd)

            # Fallback to loopback published ports when direct bridge IP is unreachable.
            docker_cmds.clear()
            with (
                mock.patch.object(subprocess, "run", side_effect=fake_run),
                mock.patch.object(backend_container, "_should_use_direct_ip", return_value=True),
                mock.patch.object(backend_container, "_tcp_reachable", return_value=False),
            ):
                with backend_container.ephemeral_backend(
                    Path(tmp),
                    target_id="dip_fallback",
                    keep_data=False,
                    direct_ip="1",
                ) as ep:
                    self.assertEqual(ep.host, "127.0.0.1")
                    self.assertEqual(ep.redis_port, 41001)
                    self.assertEqual(ep.env_overrides()["REDIS_HOST"], "127.0.0.1")
            runs = [c for c in docker_cmds if len(c) > 1 and c[1] == "run"]
            self.assertEqual(len(runs), 2)
            self.assertNotIn("-p", runs[0])
            self.assertIn("-p", runs[1])

    def test_es_disk_watermarks_configured_with_byte_thresholds(self) -> None:
        captured: list[tuple[str, str, dict]] = []

        class _FakeResp:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return None

        def fake_urlopen(req, timeout=5.0):
            import json
            captured.append((req.get_method(), req.full_url, json.loads(req.data.decode("utf-8"))))
            return _FakeResp()

        with mock.patch.object(backend_container.urllib.request, "urlopen", side_effect=fake_urlopen):
            ok = backend_container._configure_es_disk_watermarks("172.17.0.2", 9200)
        self.assertTrue(ok)
        self.assertEqual(len(captured), 1)
        method, url, body = captured[0]
        self.assertEqual(method, "PUT")
        self.assertEqual(url, "http://172.17.0.2:9200/_cluster/settings")
        self.assertEqual(body["transient"]["cluster.routing.allocation.disk.watermark.low"], "4gb")
        self.assertEqual(body["transient"]["cluster.routing.allocation.disk.watermark.high"], "2gb")
        self.assertEqual(body["transient"]["cluster.routing.allocation.disk.watermark.flood_stage"], "1gb")
        entrypoint = (Path(__file__).resolve().parents[3] / "local-mini8" / "backend" / "entrypoint.sh").read_text(encoding="utf-8")
        self.assertIn("cluster.routing.allocation.disk.watermark.high", entrypoint)

    def test_bind_mount_root_is_traversable_under_strict_umask(self) -> None:
        observed_modes: list[int] = []

        def fake_run(cmd, *, capture_output, text, check, timeout):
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
                port_map = {
                    "6379/tcp": "127.0.0.1:43001\n",
                    "9200/tcp": "127.0.0.1:43002\n",
                    "19530/tcp": "127.0.0.1:43003\n",
                }
                return subprocess.CompletedProcess(cmd, 0, port_map[cmd[3]], "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        old_umask = os.umask(0o077)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                run_dir = Path(tmp) / "run_strict"
                run_dir.mkdir()
                staging_dir = run_dir / ".history-snapshot-staging"
                seed_dir = run_dir / ".reused-backend-data"
                seed_dir.mkdir(mode=0o700)

                with mock.patch.object(subprocess, "run", side_effect=fake_run):
                    with backend_container.ephemeral_backend(
                        run_dir,
                        target_id="override_perm",
                        keep_data=True,
                        data_dir_override=staging_dir,
                        poll_interval=0.01,
                    ):
                        pass
                    with backend_container.ephemeral_backend(
                        run_dir,
                        target_id="seed_perm",
                        keep_data=False,
                        seed_data_dir=seed_dir,
                        poll_interval=0.01,
                    ):
                        pass
                    with backend_container.ephemeral_backend(
                        run_dir,
                        target_id="keep_perm",
                        keep_data=True,
                        poll_interval=0.01,
                    ):
                        pass
        finally:
            os.umask(old_umask)

        self.assertEqual(observed_modes, [0o755, 0o755, 0o755])
        entrypoint = (MINI8_DIR / "backend" / "entrypoint.sh").read_text(encoding="utf-8")
        self.assertIn("chmod 0755 /bench-data", entrypoint)


if __name__ == "__main__":
    unittest.main()
