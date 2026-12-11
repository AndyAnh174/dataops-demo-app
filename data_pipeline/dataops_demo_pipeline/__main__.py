import argparse
import os
from pathlib import Path

from dataops_demo_pipeline.pipeline import SUPPORTED_SCENARIOS, execute_pipeline


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the DataOps M3 data-quality demo")
    parser.add_argument(
        "--scenario",
        choices=sorted(SUPPORTED_SCENARIOS),
        default="none",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("artifacts/data-quality-report.json"),
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=_default_seed(),
        help="vary the batch per run (default: DATAOPS_BATCH_SEED or the CI run number)",
    )
    arguments = parser.parse_args()
    return execute_pipeline(arguments.scenario, arguments.output, arguments.seed)


def _default_seed() -> int | None:
    for name in ("DATAOPS_BATCH_SEED", "GITHUB_RUN_NUMBER", "BUILD_NUMBER"):
        value = os.environ.get(name, "").strip()
        if value.isdigit():
            return int(value)
    return None


if __name__ == "__main__":
    raise SystemExit(main())
