"""Run LoCoMo v5 through the local LLM and Embedding Gateways."""

from __future__ import annotations

import os
import sys
from pathlib import Path


_TEST_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _TEST_DIR.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

os.environ["CONFIG_FILE"] = os.getenv(
    "LOCOMO_GATEWAY_CONFIG", "config.locomo_gateway.yml"
)
_EXPLICIT_ENVIRONMENT = dict(os.environ)

try:
    import evaluation.model_access.sut_integration  # noqa: F401,E402
except ModuleNotFoundError as exc:
    if exc.name != "evaluation":
        raise
    import template.evaluation.model_access.sut_integration  # noqa: F401,E402

import test_locomo_v5 as base  # noqa: E402

try:
    from locomo.gateway_runtime import LocomoGatewayRuntime
    from locomo.runner import (
        restore_explicit_baseline_environment,
        run_with_gateways,
    )
except ModuleNotFoundError as exc:
    if exc.name != "locomo":
        raise
    from template.locomo.gateway_runtime import LocomoGatewayRuntime
    from template.locomo.runner import (
        restore_explicit_baseline_environment,
        run_with_gateways,
    )

restore_explicit_baseline_environment(base, _EXPLICIT_ENVIRONMENT)


def main() -> int:
    config_path = Path(base.CONFIG_PATH).resolve()
    runtime = LocomoGatewayRuntime.from_environment(
        runtime_dir=Path(base._out_dir).resolve() / "runtime"
    )
    return run_with_gateways(
        base,
        config_path=config_path,
        runtime=runtime,
    )


if __name__ == "__main__":
    raise SystemExit(main())
