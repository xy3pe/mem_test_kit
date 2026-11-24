import subprocess
import tempfile
import unittest
from pathlib import Path

from infra.competition_gateway_router.switch_backend import (
    RouterSwitchError,
    render_config,
    switch_backend,
    validate_backend,
)


class GatewayRouterTests(unittest.TestCase):
    def test_render_requires_one_safe_backend(self) -> None:
        template = "upstream active { server __ACTIVE_GATEWAY__; }\n"
        self.assertIn("server llm-proxy-green:8000", render_config(
            template,
            "llm-proxy-green:8000",
        ))
        with self.assertRaises(RouterSwitchError):
            validate_backend("http://llm-proxy:8000")
        with self.assertRaises(RouterSwitchError):
            validate_backend("llm-proxy:70000")
        with self.assertRaises(RouterSwitchError):
            render_config("server fixed;", "llm-proxy:8000")

    def test_switch_checks_health_writes_config_and_reloads(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            template = root / "nginx.conf.template"
            output = root / "default.conf"
            compose = root / "compose.yml"
            override = root / "compose.override.yml"
            env_file = root / "server.env"
            template.write_text(
                "server __ACTIVE_GATEWAY__;\n",
                encoding="utf-8",
            )
            compose.write_text("services: {}\n", encoding="utf-8")
            override.write_text("services: {}\n", encoding="utf-8")
            env_file.write_text("COMPOSE_PROJECT_NAME=test\n", encoding="utf-8")
            commands: list[list[str]] = []

            def runner(command):
                commands.append(list(command))
                return subprocess.CompletedProcess(
                    list(command),
                    0,
                    stdout="ok",
                    stderr="",
                )

            switch_backend(
                template_path=template,
                output_path=output,
                backend="llm-proxy-green:8000",
                compose_files=[compose, override],
                compose_service="gateway-router",
                env_file=env_file,
                runner=runner,
            )

            self.assertEqual(
                output.read_text(encoding="utf-8"),
                "server llm-proxy-green:8000;\n",
            )
            self.assertEqual(len(commands), 3)
            self.assertEqual(
                commands[0][:10],
                [
                    "docker",
                    "compose",
                    "--env-file",
                    str(env_file),
                    "-f",
                    str(compose),
                    "-f",
                    str(override),
                    "exec",
                    "-T",
                ],
            )
            self.assertEqual(commands[0][-1], "http://llm-proxy-green:8000/health")
            self.assertEqual(commands[1][-1], "-t")
            self.assertEqual(commands[2][-2:], ["-s", "reload"])

    def test_failed_reload_restores_previous_config(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            template = root / "nginx.conf.template"
            output = root / "default.conf"
            compose = root / "compose.yml"
            env_file = root / "server.env"
            template.write_text("server __ACTIVE_GATEWAY__;\n", encoding="utf-8")
            output.write_text("server old:8000;\n", encoding="utf-8")
            compose.write_text("services: {}\n", encoding="utf-8")
            env_file.write_text("COMPOSE_PROJECT_NAME=test\n", encoding="utf-8")

            def runner(command):
                return subprocess.CompletedProcess(
                    list(command),
                    1 if command[-1] == "reload" else 0,
                    stdout="",
                    stderr="reload failed",
                )

            with self.assertRaises(RouterSwitchError):
                switch_backend(
                    template_path=template,
                    output_path=output,
                    backend="llm-proxy-green:8000",
                    compose_files=[compose],
                    compose_service="gateway-router",
                    env_file=env_file,
                    runner=runner,
                )
            self.assertEqual(
                output.read_text(encoding="utf-8"),
                "server old:8000;\n",
            )


if __name__ == "__main__":
    unittest.main()
