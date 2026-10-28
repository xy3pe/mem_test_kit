from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[4]


class LaunchResumeContractTests(unittest.TestCase):
    def test_resume_restores_requested_operational_controls(self) -> None:
        commit = "a" * 40
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw).resolve()
            tools = root / "tools"
            tools.mkdir()
            launch = tools / "launch.sh"
            shutil.copy2(ROOT / "template/runtime_tools/launch.sh", launch)
            (tools / "samples_full.txt").write_text("0\n", encoding="utf-8")
            eval_config = root / "evaluation/configs/longmemeval_0804.yml"
            eval_config.parent.mkdir(parents=True)
            shutil.copy2(
                ROOT / "template/evaluation/configs/longmemeval_0804.yml",
                eval_config,
            )

            exp = root / "result"
            runtime = exp / "runtime"
            runtime.mkdir(parents=True)
            identity = root / "identity.json"
            identity.write_text("{}\n", encoding="utf-8")
            shutil.copy2(identity, runtime / "identity.json")
            (runtime / "manifest.txt").write_text("manifest\n", encoding="utf-8")

            chat_key = root / "chat.key"
            embedding_key = root / "embed.key"
            chat_key.write_text("chat\n", encoding="utf-8")
            embedding_key.write_text("embedding\n", encoding="utf-8")

            bin_dir = root / "bin"
            bin_dir.mkdir()
            fake_python = bin_dir / "python"
            fake_python.write_text(
                """#!/usr/bin/env bash
set -euo pipefail
if [[ "$*" == *"identity_cli fields"* ]]; then
  printf 'kit\\t%s\\trelease\\tmethod\\tdeployment\\tllm-policy,embedding-policy\\n' "$LAUNCH_TEST_COMMIT"
fi
exit 0
""",
                encoding="utf-8",
            )
            fake_stat = bin_dir / "stat"
            fake_stat.write_text("#!/usr/bin/env bash\nprintf '600\\n'\n", encoding="utf-8")
            fake_ss = bin_dir / "ss"
            fake_ss.write_text(
                """#!/usr/bin/env bash
printf 'capture=%s/%s/%s/%s\\n' \\
  "$MODEL_IO_CAPTURE_ENABLED" \\
  "$MODEL_IO_CAPTURE_STAGES" \\
  "$MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE" \\
  "$MODEL_IO_CAPTURE_MAX_CASE_BYTES" >&2
printf 'LISTEN 0 4096 127.0.0.1:16379\\n'
""",
                encoding="utf-8",
            )
            for executable in (fake_python, fake_stat, fake_ss):
                executable.chmod(0o755)

            config = root / "config.env"
            config.write_text(
                "\n".join(
                    [
                        f"PYTHON_BIN={shlex.quote(str(fake_python))}",
                        f"BASE={shlex.quote(str(root / 'base'))}",
                        f"CACHE_ROOT={shlex.quote(str(root / 'cache'))}",
                        f"CHAT_KEY_FILE={shlex.quote(str(chat_key))}",
                        f"EMBED_KEY_FILE={shlex.quote(str(embedding_key))}",
                        "REDIS_PORT=16379",
                        "BGE_PORT=16380",
                        "QA_CHAT_PORT=16381",
                        "CHAT_MODEL=test-chat",
                        "ANSWER_JUDGE_MODEL=test-qa-chat",
                        "EMBED_MODEL=test-embedding",
                        "EXTRACT_REASONING_EFFORT=low",
                        "ANSWER_JUDGE_REASONING_EFFORT=low",
                        "ANSWER_JUDGE_THINKING_ENABLED=true",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (tools / "run.env").write_text(
                "\n".join(
                    [
                        f"EXP={shlex.quote(str(exp))}",
                        f"REPO={shlex.quote(str(root))}",
                        f"COMMIT={shlex.quote(commit)}",
                        "RUN_DATE=20261026",
                        "RUN_ID=resume-test",
                        "ATTEMPT_ID=1",
                        "RUN_LABEL=nightly",
                        "ATTEMPT_KIND=new_run",
                        "WORKERS=3",
                        "SKIP_PREFLIGHT=false",
                        "MODEL_IO_CAPTURE_ENABLED=true",
                        "MODEL_IO_CAPTURE_STAGES=dedup.batch,dedup.single",
                        "MODEL_IO_CAPTURE_MAX_CASES_PER_STAGE=7",
                        "MODEL_IO_CAPTURE_MAX_CASE_BYTES=4096",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )


            env = {
                **os.environ,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "LAUNCH_TEST_COMMIT": commit,
                "MEM2_LME_CONFIG": str(config),
            }
            result = subprocess.run(
                [
                    "bash",
                    str(launch),
                    "--resume",
                    "--exp",
                    str(exp),
                    "--commit",
                    commit,
                    "--run-date",
                    "20261026",
                    "--identity-file",
                    str(identity),
                    "--run-id",
                    "resume-test",
                    "--attempt-id",
                    "1",
                    "--workers",
                    "7",
                    "--skip-preflight",
                    "true",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )

            self.assertEqual(result.returncode, 5, result.stdout + result.stderr)
            self.assertIn("port already in use", result.stderr)
            self.assertIn(
                "capture=true/dedup.batch,dedup.single/7/4096",
                result.stderr,
            )
            launch_text = launch.read_text(encoding="utf-8")
            restore_at = launch_text.index("WORKERS=$requested_workers")
            self.assertLess(
                launch_text.index("requested_workers=$WORKERS"),
                launch_text.index('source "$TOOLS/run.env"'),
            )
            self.assertLess(
                launch_text.index("requested_skip_preflight=$SKIP_PREFLIGHT"),
                launch_text.index('source "$TOOLS/run.env"'),
            )
            self.assertLess(launch_text.index('source "$TOOLS/run.env"'), restore_at)

    def test_new_run_samples_file_argument_overrides_runtime_config(self) -> None:
        commit = "a" * 40
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw).resolve()
            tools = root / "tools"
            tools.mkdir()
            launch = tools / "launch.sh"
            shutil.copy2(ROOT / "template/runtime_tools/launch.sh", launch)
            requested_samples = root / "requested-samples.txt"
            configured_samples = root / "configured-samples.txt"
            requested_samples.write_text("0\n4\n", encoding="utf-8")
            configured_samples.write_text("0\n1\n2\n", encoding="utf-8")
            eval_config = root / "evaluation/configs/longmemeval_0804.yml"
            eval_config.parent.mkdir(parents=True)
            shutil.copy2(
                ROOT / "template/evaluation/configs/longmemeval_0804.yml",
                eval_config,
            )

            identity = root / "identity.json"
            identity.write_text("{}\n", encoding="utf-8")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            fake_python = bin_dir / "python"
            fake_python.write_text(
                """#!/usr/bin/env bash
set -euo pipefail
if [[ "$*" == *"identity_cli fields"* ]]; then
  printf 'kit\\t%s\\trelease\\tmethod\\tdeployment\\tllm-policy,embedding-policy\\n' "$LAUNCH_TEST_COMMIT"
fi
exit 0
""",
                encoding="utf-8",
            )
            fake_python.chmod(0o755)

            config = root / "config.env"
            config.write_text(
                "\n".join(
                    [
                        f"PYTHON_BIN={shlex.quote(str(fake_python))}",
                        f"BASE={shlex.quote(str(root / 'base'))}",
                        f"CACHE_ROOT={shlex.quote(str(root / 'cache'))}",
                        f"SAMPLES_FILE={shlex.quote(str(configured_samples))}",
                        f"CHAT_KEY_FILE={shlex.quote(str(root / 'missing-chat.key'))}",
                        f"EMBED_KEY_FILE={shlex.quote(str(root / 'missing-embed.key'))}",
                        "REDIS_PORT=16379",
                        "BGE_PORT=16380",
                        "QA_CHAT_PORT=16381",
                        "CHAT_MODEL=test-chat",
                        "ANSWER_JUDGE_MODEL=test-qa-chat",
                        "EMBED_MODEL=test-embedding",
                        "EXTRACT_REASONING_EFFORT=low",
                        "ANSWER_JUDGE_REASONING_EFFORT=low",
                        "ANSWER_JUDGE_THINKING_ENABLED=true",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            env = {
                **os.environ,
                "LAUNCH_TEST_COMMIT": commit,
                "MEM2_LME_CONFIG": str(config),
            }
            result = subprocess.run(
                [
                    "bash",
                    str(launch),
                    "--exp",
                    str(root / "result"),
                    "--commit",
                    commit,
                    "--run-date",
                    "20261028",
                    "--identity-file",
                    str(identity),
                    "--run-id",
                    "partial-reuse-test",
                    "--attempt-id",
                    "1",
                    "--samples-file",
                    str(requested_samples),
                    "--workers",
                    "2",
                    "--skip-preflight",
                    "true",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )

            self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
            self.assertEqual(
                (tools / "samples_active.txt").read_text(encoding="utf-8"),
                "0\n4\n",
            )


if __name__ == "__main__":
    unittest.main()
