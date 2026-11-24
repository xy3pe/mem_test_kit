from __future__ import annotations

import hashlib
import json
import stat
import sys
import tempfile
import unittest

from pathlib import Path
from unittest import mock

from infra.memos import memosctl
from infra.memos import render_runtime_env


ROOT = Path(__file__).resolve().parents[3]
COMPOSE = ROOT / "infra/memos/compose.yml"

EXPECTED_LLM_MODEL_FIELDS = (
    "MOS_CHAT_MODEL",
    "MEMRADER_MODEL",
    "MEMREADER_GENERAL_MODEL",
    "MEMSCHEDULER_MODEL",
    "PREFERENCE_EXTRACTOR_MODEL",
    "FEEDBACK_MODEL",
    "SUGGESTION_MODEL",
    "DOCUMENT_PARSER_MODEL",
    "IMAGE_PARSER_MODEL",
    "QWEN_MODEL",
)

EXPECTED_COMPOSE_MODELS = {
    **{name: "GLM-5.2" for name in EXPECTED_LLM_MODEL_FIELDS},
    "CHAT_MODEL_LIST": "[]",
    "PLAYGROUND_CHAT_MODEL_LIST": "[]",
    "MEMREADER_ENABLE_BACKUP": "false",
    "QWEN_API_KEY": "",
    "MOS_EMBEDDER_BACKUP_CLIENT": "false",
    "MOS_EMBEDDER_BACKUP_MODEL": "BAAI/bge-m3",
    "MOS_EMBEDDER_MODEL": "BAAI/bge-m3",
    "MOS_RERANKER_BACKEND": "noop",
    "OPENAI_API_BASE": "http://llm-gateway:8000/v1",
    "MEMRADER_API_BASE": "http://llm-gateway:8000/v1",
    "MEMSCHEDULER_REDIS_HOST": "memos-scheduler-redis",
    "MOS_EMBEDDER_HEADERS_EXTRA": '{"X-Mem2-Stage":"memory_build.embedding"}',
}


def _runtime_values(root: Path) -> dict[str, str]:
    source = root / "MemOS"
    server = root / "agent-memory"
    script_dir = server / "locomo"
    script_dir.mkdir(parents=True)
    (script_dir / "test_locomo_gateway_v1.py").write_text("", encoding="utf-8")
    (script_dir / "test_locomo_v5.py").write_text("", encoding="utf-8")
    (script_dir / "config.locomo_gateway.yml").write_text("memory_api: {}\n", encoding="utf-8")
    (script_dir / "locomo10.json").write_text("[]\n", encoding="utf-8")
    source.mkdir()
    python = server / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text("#!/bin/sh\n", encoding="utf-8")
    python.chmod(0o700)
    llm_keys = root / "llm.keys"
    llm_keys.write_text(
        "key-1\nkey-2\nkey-3\nkey-4\n",
        encoding="utf-8",
    )
    llm_keys.chmod(0o600)
    embedding_keys = root / "embedding.keys"
    embedding_keys.write_text("embedding-key\n", encoding="utf-8")
    embedding_keys.chmod(0o600)
    gateway_runtime = root / "gateway-runtime"
    gateway_runtime.mkdir(mode=0o700)
    llm_gateway_config = gateway_runtime / "llm-gateway.json"
    llm_gateway_config.write_text(
        json.dumps(
            {
                "schema_version": 3,
                "revision": 1,
                "model_routes": {"GLM-5.2": "glm-5.2"},
                "upstreams": [
                    {
                        "id": "primary",
                        "url": "http://provider.example/v1/chat/completions",
                        "model": "GLM-5.2",
                        "canonical_model_id": "glm-5.2",
                        "request_timeout_seconds": 1800,
                    }
                ],
                "credentials": [
                    {
                        "id": f"key-{index}",
                        "api_key": key,
                        "upstream_id": "primary",
                        "max_inflight": 10,
                    }
                    for index, key in enumerate(
                        ["key-1", "key-2", "key-3", "key-4"], start=1
                    )
                ],
                "max_upstream_concurrency": 40,
                "rpm_limit": 60,
                "rate_limit_cooldown_seconds": 60.0,
                "request_timeout_seconds": 1800,
                "quota_reset_time": "00:00",
                "quota_reset_timezone": "Asia/Shanghai",
                "quota_fallback_probe_interval_seconds": 3600.0,
                "cache_mode": "read-write",
                "cache_path": "/cache/cache.sqlite3",
                "cache_reader_connections": 2,
                "cache_writer_queue_size": 2048,
                "cache_zlib_level": 3,
                "cache_busy_timeout_ms": 5000,
                "cache_write_wait_seconds": 5.0,
            }
        ),
        encoding="utf-8",
    )
    llm_gateway_config.chmod(0o600)
    gateway_manifest = gateway_runtime / "gateway-manifest.json"
    gateway_manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "providers": {
                    "llm": {
                        "config_file": str(llm_gateway_config),
                        "url": "http://127.0.0.1:8000",
                        "pid_file": str(gateway_runtime / "llm.pid"),
                        "log_file": str(gateway_runtime / "llm.log"),
                        "local_tokens": [
                            "library-token",
                            "mem2-extract",
                            "mem2-qa",
                        ],
                    },
                    "embedding": {
                        "config_file": str(root / "embedding-gateway.json"),
                        "url": "http://127.0.0.1:8000",
                        "pid_file": str(root / "embedding.pid"),
                        "log_file": str(root / "embedding.log"),
                        "local_tokens": ["mem2-local"],
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    gateway_manifest.chmod(0o600)
    return {
        "MEMOS_SOURCE_DIR": str(source),
        "MEMOS_BUILD_CONTEXT": str(root / "build-context"),
        "MEMOS_RESULTS_DIR": str(root / "results"),
        "MEMOS_RELEASE_ROOT": str(root / "release"),
        "MEMOS_GATEWAY_RUNTIME_DIR": str(gateway_runtime),
        "MEMOS_API_IMAGE": "local/memos:d326a641",
        "MEMOS_LLM_MODEL": "GLM-5.2",
        "MEMOS_EMBED_MODEL": "BAAI/bge-m3",
        "MEMOS_LLM_TOKEN": "library-token",
        "MEMOS_LLM_UPSTREAM_URL": "http://provider.example/v1",
        "MEMOS_EMBED_TOKEN": "library-token",
        "NEO4J_PASSWORD": "private-password",
        "LOCOMO_SERVER_ROOT": str(server),
        "LOCOMO_SERVER_SCRIPT": str(script_dir / "test_locomo_gateway_v1.py"),
        "LOCOMO_GATEWAY_CONFIG": str(script_dir / "config.locomo_gateway.yml"),
        "LOCOMO_PYTHON": str(python),
        "LOCOMO_LLM_UPSTREAM_URL": "http://provider.example/v1",
        "LOCOMO_LLM_GATEWAY_URL": "http://127.0.0.1:18959",
        "LOCOMO_LLM_GATEWAY_MANIFEST": str(gateway_manifest),
        "LOCOMO_EMBED_UPSTREAM_URL": "http://provider.example",
        "LOCOMO_LLM_KEY_FILE": str(root / "llm.keys"),
        "LOCOMO_EMBED_KEY_FILE": str(root / "embedding.keys"),
        "LOCOMO_LLM_MODEL": "GLM-5.2",
        "LOCOMO_EMBED_MODEL": "BAAI/bge-m3",
        "LOCOMO_CACHE_PATH": str(root / "cache/cache.sqlite3"),
        "LOCOMO_CACHE_DIR": str(root / "cache"),
        "LOCOMO_LLM_GLOBAL_CONCURRENCY": "40",
        "LOCOMO_LLM_MAX_INFLIGHT_PER_KEY": "10",
        "LOCOMO_LLM_RPM_LIMIT": "60",
        "LOCOMO_CACHE_MODE": "read-write",
        "MEMOS_SCHEDULER_WORKERS": "10",
        "MEMOS_GATEWAY_NETWORK": "aml-commercial-v1_default",
    }


def _write_private_env(path: Path, values: dict[str, str]) -> None:
    path.write_text(
        "".join(f"{name}={value}\n" for name, value in values.items()),
        encoding="utf-8",
    )
    path.chmod(0o600)


class RendererTests(unittest.TestCase):
    def test_renders_required_gateway_and_server_models(self) -> None:
        values = {name: f"value-{index}" for index, name in enumerate(render_runtime_env.REQUIRED_FIELDS)}
        output = render_runtime_env.render(values)

        self.assertIn("MEMOS_LLM_MODEL=value-", output)
        self.assertIn("LOCOMO_LLM_MODEL=value-", output)
        self.assertIn("LOCOMO_EMBED_MODEL=value-", output)
        self.assertIn("MEMOS_BUILD_CONTEXT=value-", output)
        self.assertNotIn("MEMOS_EVAL_IMAGE", render_runtime_env.REQUIRED_FIELDS)
        self.assertNotIn("MEMOS_MEMORY_EVAL_ROOT", render_runtime_env.REQUIRED_FIELDS)

    def test_gateway_policy_is_restricted_to_runtime_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "llm-gateway.json"
            path.write_text(
                json.dumps(
                    {
                        "schema_version": 3,
                        "max_upstream_concurrency": 40,
                        "max_inflight_per_key": 10,
                        "rpm_limit": 60,
                        "quota_fallback_probe_interval_seconds": 3600.0,
                        "rate_limit_cooldown_seconds": 60.0,
                        "quota_reset_time": "00:00",
                        "quota_reset_timezone": "Asia/Shanghai",
                        "quota_fallback_probe_interval_seconds": 3600.0,
                        "cache_mode": "read-write",
                        "cache_reader_connections": 2,
                        "cache_writer_queue_size": 2048,
                        "cache_zlib_level": 3,
                        "cache_busy_timeout_ms": 5000,
                        "cache_write_wait_seconds": 5.0,
                        "api_keys": ["provider-secret"],
                    }
                ),
                encoding="utf-8",
            )
            values = render_runtime_env._gateway_policy(
                path,
                render_runtime_env._LLM_POLICY_FIELDS,
                schema_version=3,
            )
        self.assertEqual(values["LOCOMO_LLM_GLOBAL_CONCURRENCY"], "40")
        self.assertEqual(values["LOCOMO_CACHE_MODE"], "read-write")
        self.assertNotIn("provider-secret", "".join(values.values()))

    def test_cli_renders_reference_policy_without_provider_keys(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest = root / "gateway-manifest.json"
            manifest.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "providers": {
                            "llm": {"local_tokens": ["mem2-extract"]},
                            "embedding": {"local_tokens": ["mem2-local"]},
                        },
                    }
                ),
                encoding="utf-8",
            )
            llm = root / "llm-gateway.json"
            llm.write_text(
                json.dumps(
                    {
                        "schema_version": 3,
                        "model_routes": {"GLM-5.2": "glm-5.2"},
                        "upstreams": [
                            {
                                "id": "primary",
                                "url": "http://provider.example/v1/chat/completions",
                                "model": "GLM-5.2",
                                "canonical_model_id": "glm-5.2",
                                "request_timeout_seconds": 1800,
                            }
                        ],
                        "credentials": [
                            {
                                "id": "key-1",
                                "api_key": "provider-secret",
                                "upstream_id": "primary",
                                "max_inflight": 10,
                            }
                        ],
                        "max_upstream_concurrency": 40,
                        "rpm_limit": 60,
                        "rate_limit_cooldown_seconds": 60.0,
                        "request_timeout_seconds": 1800,
                        "quota_reset_time": "00:00",
                        "quota_reset_timezone": "Asia/Shanghai",
                        "quota_fallback_probe_interval_seconds": 3600.0,
                        "cache_mode": "read-write",
                        "cache_reader_connections": 2,
                        "cache_writer_queue_size": 2048,
                        "cache_zlib_level": 3,
                        "cache_busy_timeout_ms": 5000,
                        "cache_write_wait_seconds": 5.0,
                    }
                ),
                encoding="utf-8",
            )
            embedding = root / "embedding-gateway.json"
            embedding.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "max_upstream_concurrency": 128,
                        "max_inflight_per_key": 128,
                        "rpm_limit": 2000,
                        "tpm_limit": 500000,
                        "rate_limit_scope": "per_token",
                        "rate_limit_cooldown_seconds": 30.0,
                        "api_keys": ["provider-secret"],
                    }
                ),
                encoding="utf-8",
            )
            output = root / "runtime.env"
            llm_keys = root / "llm.keys"
            llm_keys.write_text("key-1\nkey-2\nkey-3\nkey-4\n", encoding="utf-8")
            llm_keys.chmod(0o600)
            embedding_keys = root / "embedding.keys"
            embedding_keys.write_text("embed-1\n", encoding="utf-8")
            embedding_keys.chmod(0o600)
            argv = [
                "render_runtime_env",
                "--manifest",
                str(manifest),
                "--llm-gateway-config",
                str(llm),
                "--embedding-gateway-config",
                str(embedding),
                "--output",
                str(output),
                "--llm-key-file",
                str(llm_keys),
                "--embedding-key-file",
                str(embedding_keys),
                "--cache-path",
                str(root / "cache/llm-response-v1/cache.sqlite3"),
            ]
            with (
                mock.patch.object(sys, "argv", argv),
                mock.patch.object(
                    render_runtime_env.os, "geteuid", return_value=0
                ),
                mock.patch.object(render_runtime_env.os, "chown") as chown,
            ):
                self.assertEqual(render_runtime_env.main(), 0)
            chowned = {Path(call.args[0]) for call in chown.call_args_list}
            self.assertIn((root / "gateway-runtime").resolve(), chowned)
            self.assertIn(
                (root / "gateway-runtime/llm-gateway.json").resolve(),
                chowned,
            )
            self.assertIn((root / "cache/llm-response-v1").resolve(), chowned)
            rendered = output.read_text(encoding="utf-8")
        self.assertIn("LOCOMO_LLM_GLOBAL_CONCURRENCY=40", rendered)
        self.assertIn(
            "LOCOMO_LLM_UPSTREAM_URL=http://113.46.219.251:8080/v1",
            rendered,
        )
        self.assertIn("MEMOS_LLM_MODEL=GLM-5.2", rendered)
        self.assertIn("LOCOMO_LLM_MODEL=GLM-5.2", rendered)
        self.assertIn(f"LOCOMO_LLM_KEY_FILE={llm_keys}", rendered)
        self.assertIn(f"LOCOMO_EMBED_KEY_FILE={embedding_keys}", rendered)
        self.assertIn(
            "LOCOMO_EMBED_UPSTREAM_URL=https://api.siliconflow.cn/v1",
            rendered,
        )
        self.assertNotIn("azpro", rendered)
        self.assertIn("LOCOMO_EMBED_MAX_INFLIGHT_PER_KEY=128", rendered)
        self.assertIn("LOCOMO_CACHE_MODE=read-write", rendered)
        self.assertIn(f"MEMOS_RUNTIME_ENV_FILE={output.resolve()}", rendered)
        self.assertNotIn("provider-secret", rendered)

    def test_private_file_is_written_mode_0600_and_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "runtime.env"
            render_runtime_env.write_private(path, "A=1\n")

            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            with self.assertRaises(FileExistsError):
                render_runtime_env.write_private(path, "A=2\n")


class ComposeContractTests(unittest.TestCase):
    def test_compose_is_a_bounded_four_service_default_stack(self) -> None:
        compose = COMPOSE.read_text(encoding="utf-8")

        for service in (
            "llm-gateway:",
            "memos:",
            "neo4j:",
            "qdrant:",
            "redis:",
        ):
            self.assertIn(service, compose)
        self.assertNotIn("evaluation:", compose)
        self.assertNotIn("profiles:", compose)
        self.assertNotIn("MOS_TEXT_MEM_TYPE", compose)
        self.assertIn('ASYNC_MODE: async', compose)
        self.assertIn('MOS_ENABLE_SCHEDULER: "true"', compose)
        self.assertIn("MEMSCHEDULER_REDIS_HOST: memos-scheduler-redis", compose)
        self.assertIn("- memos-scheduler-redis", compose)
        self.assertIn('MOS_CHAT_MODEL: ${MEMOS_LLM_MODEL:-GLM-5.2}', compose)
        for name in EXPECTED_LLM_MODEL_FIELDS:
            self.assertIn(
                f"{name}: ${{MEMOS_LLM_MODEL:-GLM-5.2}}",
                compose,
            )
        for expected in (
            'CHAT_MODEL_LIST: "[]"',
            'PLAYGROUND_CHAT_MODEL_LIST: "[]"',
            'MEMREADER_ENABLE_BACKUP: "false"',
            'QWEN_API_KEY: ""',
            'MOS_EMBEDDER_BACKUP_CLIENT: "false"',
            'MOS_EMBEDDER_BACKUP_MODEL: ${MEMOS_EMBED_MODEL:-BAAI/bge-m3}',
            'MOS_RERANKER_BACKEND: noop',
            'MOS_EMBEDDER_HEADERS_EXTRA: \'{"X-Mem2-Stage":"memory_build.embedding"}\'',
        ):
            self.assertIn(expected, compose)
        self.assertIn("mem_limit: 3g", compose)
        self.assertIn("mem_limit: 4g", compose)
        self.assertIn("mem_limit: 1g", compose)
        self.assertIn("mem_limit: 512m", compose)
        self.assertIn(
            "/template/gateway:/app/gateway:ro",
            compose,
        )

    def test_stop_command_never_deletes_named_volumes(self) -> None:
        command = memosctl.compose_command(
            compose_file=COMPOSE,
            env_file=Path("/private/runtime.env"),
            arguments=["down"],
        )
        self.assertEqual(command[-1], "down")
        self.assertNotIn("-v", command)
        self.assertNotIn("--volumes", command)


    def test_rendered_compose_checks_every_memos_model_role(self) -> None:
        expected = dict(EXPECTED_COMPOSE_MODELS)
        rendered = json.dumps(
            {
                "services": {
                    "memos": {
                        "environment": expected,
                        "build": {
                            "context": "/private/build-context",
                            "dockerfile": "Dockerfile",
                        },
                    },
                    "llm-gateway": {},
                    "redis": {
                        "networks": {
                            "memos": {
                                "aliases": ["memos-scheduler-redis"]
                            }
                        }
                    },
                }
            }
        )
        with mock.patch.object(
            memosctl,
            "_run",
            return_value=mock.Mock(stdout=rendered),
        ):
            actual = memosctl._check_compose_models(
                compose_file=COMPOSE,
                env_file=Path("/private/runtime.env"),
                expected_build_context=Path("/private/build-context"),
            )
        self.assertEqual(actual, expected)

        missing_alias = json.dumps(
            {
                "services": {
                    "memos": {
                        "environment": expected,
                        "build": {
                            "context": "/private/build-context",
                            "dockerfile": "Dockerfile",
                        },
                    },
                    "llm-gateway": {},
                    "redis": {"networks": {"memos": {"aliases": ["redis"]}}},
                }
            }
        )
        with mock.patch.object(
            memosctl,
            "_run",
            return_value=mock.Mock(stdout=missing_alias),
        ):
            with self.assertRaisesRegex(
                memosctl.PreflightError, "dedicated network alias"
            ):
                memosctl._check_compose_models(
                    compose_file=COMPOSE,
                    env_file=Path("/private/runtime.env"),
                    expected_build_context=Path("/private/build-context"),
                )

        drifted = dict(expected, MEMREADER_GENERAL_MODEL="other-model")
        with mock.patch.object(
            memosctl,
            "_run",
            return_value=mock.Mock(
                stdout=json.dumps(
                    {
                        "services": {
                            "memos": {
                                "environment": drifted,
                                "build": {
                                    "context": str(COMPOSE.parent),
                                    "dockerfile": "Dockerfile",
                                    "additional_contexts": {
                                        "memos_source": "/private/MemOS"
                                    },
                                },
                            },
                            "llm-gateway": {},
                            "redis": {
                                "networks": {
                                    "memos": {
                                        "aliases": ["memos-scheduler-redis"]
                                    }
                                }
                            },
                        }
                    }
                )
            ),
        ):
            with self.assertRaisesRegex(
                memosctl.PreflightError, "rendered MemOS model settings"
            ):
                memosctl._check_compose_models(
                    compose_file=COMPOSE,
                    env_file=Path("/private/runtime.env"),
                    expected_build_context=COMPOSE.parent,
                )


class ServerFileHashTests(unittest.TestCase):

    def test_rendered_compose_rejects_missing_no_thinking_build_patch(self) -> None:
        rendered = json.dumps(
            {
                "services": {
                    "memos": {
                        "environment": dict(EXPECTED_COMPOSE_MODELS),
                        "build": {
                            "context": str(COMPOSE.parent),
                            "dockerfile": "docker/Dockerfile",
                            "additional_contexts": {
                                "memos_source": "/private/MemOS"
                            },
                        },
                    },
                    "llm-gateway": {},
                }
            }
        )
        with mock.patch.object(
            memosctl,
            "_run",
            return_value=mock.Mock(stdout=rendered),
        ):
            with self.assertRaisesRegex(
                memosctl.PreflightError, "release Dockerfile"
            ):
                memosctl._check_compose_models(
                    compose_file=COMPOSE,
                    env_file=Path("/private/runtime.env"),
                    expected_build_context=COMPOSE.parent,
                )

    def test_hash_gate_accepts_exact_server_files_and_rejects_drift(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            expected = {}
            for relative in memosctl.SERVER_FILE_SHA256:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(relative, encoding="utf-8")
                expected[relative] = hashlib.sha256(path.read_bytes()).hexdigest()

            with mock.patch.dict(
                memosctl.SERVER_FILE_SHA256,
                expected,
                clear=True,
            ):
                self.assertEqual(memosctl._check_server_files(root), expected)
                (root / "locomo/prompts.py").write_text(
                    "drifted", encoding="utf-8"
                )
                with self.assertRaisesRegex(
                    memosctl.PreflightError, "hash mismatch"
                ):
                    memosctl._check_server_files(root)

class ServerEnvironmentTests(unittest.TestCase):
    def test_runtime_options_are_accepted_after_subcommand(self) -> None:
        args = memosctl._parser().parse_args(
            [
                "preflight",
                "--env-file",
                "/private/runtime.env",
                "--compose-file",
                "/private/compose.yml",
            ]
        )
        self.assertEqual(args.env_file, Path("/private/runtime.env"))
        self.assertEqual(args.compose_file, Path("/private/compose.yml"))

    def test_default_repo_root_is_the_release_root(self) -> None:
        args = memosctl._parser().parse_args(["preflight"])
        self.assertEqual(args.repo_root, ROOT)

    def test_full_run_preserves_server_locomo_parameters(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            values = _runtime_values(root)
            environment = memosctl.server_environment(
                values,
                repo_root=ROOT,
                output_dir=root / "results/full/run-1",
                run_tag="run-1",
                mode="full",
                concurrency=10,
            )

        self.assertEqual(environment["MAX_SESSIONS"], "0")
        self.assertEqual(environment["MAX_QA"], "0")
        self.assertEqual(environment["CUTOFFS"], "10,20,50,100,200")
        self.assertEqual(environment["RECALL_TOP_K"], "200")
        self.assertEqual(environment["MAX_TURNS"], "0")
        self.assertEqual(environment["MEMOS_FULL_HISTORY_REQUIRED"], "1")
        self.assertEqual(environment["EXTRACT_REASONING_EFFORT"], "")
        self.assertEqual(environment["EXTRACT_THINKING_ENABLED"], "false")
        self.assertEqual(environment["ANSWER_JUDGE_REASONING_EFFORT"], "")
        self.assertEqual(environment["ANSWER_JUDGE_THINKING_ENABLED"], "false")
        self.assertEqual(environment["CONCURRENCY"], "10")
        self.assertNotIn("CONV_IDS", environment)

    def test_smoke_reuses_server_main_script_parameters(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            values = _runtime_values(root)
            environment = memosctl.server_environment(
                values,
                repo_root=ROOT,
                output_dir=root / "results/smoke/run-1",
                run_tag="run-1",
                mode="smoke",
                concurrency=20,
            )

        self.assertEqual(environment["CONV_IDS"], "0")
        self.assertEqual(environment["MAX_SESSIONS"], "1")
        self.assertEqual(environment["MAX_TURNS"], "5")
        self.assertEqual(environment["MAX_QA"], "1")
        self.assertEqual(environment["CUTOFFS"], "10")
        self.assertEqual(environment["MEMOS_FULL_HISTORY_REQUIRED"], "0")
        self.assertEqual(environment["CONCURRENCY"], "1")

    def test_concurrency_above_twenty_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            values = _runtime_values(root)
            with self.assertRaisesRegex(ValueError, "between 1 and 20"):
                memosctl.server_environment(
                    values,
                    repo_root=ROOT,
                    output_dir=root / "results/full/run-1",
                    run_tag="run-1",
                    mode="full",
                    concurrency=21,
                )


class LauncherTests(unittest.TestCase):
    def test_up_runs_preflight_build_start_then_status(self) -> None:
        calls: list[str] = []
        with (
            mock.patch.object(
                memosctl,
                "_preflight",
                side_effect=lambda *args, **kwargs: calls.append("preflight") or {},
            ),
            mock.patch.object(
                memosctl,
                "_build_stack",
                side_effect=lambda args: calls.append("build"),
            ),
            mock.patch.object(
                memosctl,
                "_start_stack",
                side_effect=lambda args: calls.append("start"),
            ),
            mock.patch.object(
                memosctl,
                "_status",
                side_effect=lambda args: calls.append("status") or {},
            ),
            mock.patch("builtins.print"),
        ):
            result = memosctl.main(["up", "--confirm"])

        self.assertEqual(result, 0)
        self.assertEqual(calls, ["preflight", "build", "start", "status"])

    def test_simulate_uses_server_python_and_isolated_output(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            values = _runtime_values(root)
            server = {
                "python": values["LOCOMO_PYTHON"],
                "server_root": values["LOCOMO_SERVER_ROOT"],
                "server_script": values["LOCOMO_SERVER_SCRIPT"],
                "gateway_config": values["LOCOMO_GATEWAY_CONFIG"],
            }
            output = root / "simulation"
            with (
                mock.patch.object(memosctl, "_read_env", return_value=values),
                mock.patch.object(memosctl, "_check_models"),
                mock.patch.object(memosctl, "_check_server", return_value=server),
                mock.patch.object(
                    memosctl.subprocess,
                    "run",
                    return_value=mock.Mock(returncode=0),
                ) as run,
            ):
                result = memosctl.main(
                    [
                        "simulate",
                        "--run-tag",
                        "offline-1",
                        "--output-dir",
                        str(output),
                    ]
                )

        self.assertEqual(result, 0)
        command = run.call_args.args[0]
        self.assertEqual(command[0], values["LOCOMO_PYTHON"])
        self.assertTrue(command[1].endswith("infra/memos/memos_simulation.py"))
        self.assertIn(str(output.resolve()), command)
        self.assertNotIn("--confirm", command)

class PreflightTests(unittest.TestCase):
    def test_validates_private_files_models_network_and_resources(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            values = _runtime_values(root)
            env_file = root / "runtime.env"
            _write_private_env(env_file, values)
            meminfo = root / "meminfo"
            meminfo.write_text(
                f"MemAvailable: {(memosctl.MIN_AVAILABLE_BYTES + 1024) // 1024} kB\n",
                encoding="utf-8",
            )
            fake_disk = mock.Mock(free=memosctl.MIN_DISK_BYTES + 1024)
            with (
                mock.patch.object(memosctl, "_check_fixed_source", return_value=memosctl.FIXED_COMMIT),
                mock.patch.object(
                    memosctl,
                    "_check_server_files",
                    return_value=memosctl.SERVER_FILE_SHA256,
                ),
                mock.patch.object(
                    memosctl,
                    "_network_aliases",
                    return_value={"embedding-proxy"},
                ),
                mock.patch.object(
                    memosctl,
                    "_check_compose_models",
                    return_value=EXPECTED_COMPOSE_MODELS,
                ),
                mock.patch.object(memosctl, "_run", return_value=mock.Mock(stdout="")),
                mock.patch.object(memosctl.shutil, "disk_usage", return_value=fake_disk),
                mock.patch.object(memosctl.os, "cpu_count", return_value=8),
            ):
                result = memosctl.validate_runtime(
                    values,
                    compose_file=COMPOSE,
                    env_file=env_file,
                    check_port=False,
                    meminfo=meminfo,
                )

        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["memos_models"]["llm"], "GLM-5.2")
        self.assertEqual(result["memos_models"]["locomo_llm"], "GLM-5.2")
        self.assertEqual(result["key_pool_sizes"], {"llm": 4, "embedding": 1})
        self.assertEqual(result["scheduler_workers"], 10)
        self.assertEqual(result["scheduler_redis_host"], "memos-scheduler-redis")

    def test_llm_key_pool_requires_four_unique_private_keys(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "llm.keys"
            path.write_text("one\ntwo\nthree\n", encoding="utf-8")
            path.chmod(0o600)
            with self.assertRaisesRegex(memosctl.PreflightError, "exactly 4"):
                memosctl._check_key_pool(
                    path, "LOCOMO_LLM_KEY_FILE", minimum_keys=4
                )

            path.write_text("one\ntwo\nthree\nthree\n", encoding="utf-8")
            with self.assertRaisesRegex(memosctl.PreflightError, "duplicate"):
                memosctl._check_key_pool(
                    path, "LOCOMO_LLM_KEY_FILE", minimum_keys=4
                )

    def test_runtime_env_must_be_0600(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "runtime.env"
            path.write_text("A=1\n", encoding="utf-8")
            path.chmod(0o644)
            with self.assertRaisesRegex(memosctl.PreflightError, "0600"):
                memosctl._read_env(path)

    def test_running_threshold_allows_started_stack_with_less_headroom(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            values = _runtime_values(root)
            meminfo = root / "meminfo"
            available = memosctl.MIN_RUNNING_AVAILABLE_BYTES + 1024
            meminfo.write_text(
                f"MemAvailable: {available // 1024} kB\n",
                encoding="utf-8",
            )
            fake_disk = mock.Mock(free=memosctl.MIN_DISK_BYTES + 1024)
            with (
                mock.patch.object(memosctl.shutil, "disk_usage", return_value=fake_disk),
                mock.patch.object(memosctl.os, "cpu_count", return_value=8),
            ):
                with self.assertRaisesRegex(memosctl.PreflightError, "12.5 GiB"):
                    memosctl._check_resources(values, meminfo)
                result = memosctl._check_resources(
                    values,
                    meminfo,
                    minimum_available_bytes=(
                        memosctl.MIN_RUNNING_AVAILABLE_BYTES
                    ),
                )

        self.assertEqual(
            result["minimum_available_memory_bytes"],
            memosctl.MIN_RUNNING_AVAILABLE_BYTES,
        )

    def test_network_alias_parser_requires_gateway_names(self) -> None:
        with (
            mock.patch.object(
                memosctl,
                "_run",
                side_effect=[
                    mock.Mock(stdout=json.dumps({"container-id": {"Name": "proxy"}})),
                    mock.Mock(
                        stdout=(
                            "proxy\t"
                            + json.dumps(
                                {
                                    "network": {
                                        "Aliases": [
                                            "embedding-proxy",
                                        ]
                                    }
                                }
                            )
                            + "\n"
                        )
                    ),
                ],
            ),
        ):
            aliases = memosctl._network_aliases("network")

        self.assertEqual(set(aliases), {"embedding-proxy"})
        with mock.patch.object(
            memosctl, "_network_aliases", return_value=set()
        ):
            with self.assertRaisesRegex(RuntimeError, "missing aliases"):
                memosctl._check_gateway_aliases("network")


if __name__ == "__main__":
    unittest.main()
