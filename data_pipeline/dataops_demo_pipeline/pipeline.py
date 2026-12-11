import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import great_expectations as gx
import numpy as np
import pandas as pd
from great_expectations import expectations as gxe

CONTRACT = {"name": "customer-orders", "version": "1.0.0"}
EXPECTED_COLUMNS = ["customer_id", "age", "amount"]
SUPPORTED_SCENARIOS = {
    "none",
    "schema_drift",
    "null_rate",
    "duplicate",
    "range",
    "volume",
    "unit_shift",
}
QUARANTINE_SCENARIOS = {"null_rate", "duplicate", "range", "unit_shift"}
# A silent fault: part of the order amounts arrive in thousands (1 250.0 -> 1.25). Every
# Great Expectations check still passes; only the batch profile shows the shift.
UNIT_SHIFT_SHARE = 0.25
UNIT_SHIFT_SUSPECT_BELOW = 5.0


@dataclass(frozen=True, slots=True)
class CheckSpec:
    check_id: str
    dimension: str
    expectation_name: str
    expectation: Any
    expected: object


def build_dataframe(scenario: str, seed: int | None = None) -> pd.DataFrame:
    """One batch of customer orders.

    Without a seed the batch is the fixed reference dataset used by the unit tests. With a seed
    it is a realistic batch (row count, ages and amounts vary from run to run), which is what
    the anomaly model needs to learn the normal range of a project.
    """
    if scenario not in SUPPORTED_SCENARIOS:
        raise ValueError(f"Unsupported fault scenario: {scenario}")

    dataframe = _reference_batch(scenario) if seed is None else _random_batch(scenario, seed)
    row_count = len(dataframe.index)
    if scenario == "schema_drift":
        dataframe = dataframe.rename(columns={"amount": "total_amount"})
    elif scenario == "null_rate":
        dataframe.loc[:9, "customer_id"] = None
    elif scenario == "duplicate":
        dataframe.loc[row_count - 1, "customer_id"] = dataframe.loc[0, "customer_id"]
    elif scenario == "range":
        dataframe.loc[0, "age"] = 15
        dataframe.loc[1, "age"] = 120
        dataframe.loc[0, "amount"] = -10.0
        dataframe.loc[1, "amount"] = 20_000.0
    elif scenario == "unit_shift":
        shifted = dataframe.sample(frac=UNIT_SHIFT_SHARE, random_state=seed or 0).index
        dataframe.loc[shifted, "amount"] = (dataframe.loc[shifted, "amount"] / 1_000).round(3)
    return dataframe


def _reference_batch(scenario: str) -> pd.DataFrame:
    row_count = 20 if scenario == "volume" else 200
    return pd.DataFrame(
        {
            "customer_id": [f"CUS-{index:04d}" for index in range(row_count)],
            "age": [18 + (index % 63) for index in range(row_count)],
            "amount": [float(25 + (index * 17) % 5_000) for index in range(row_count)],
        }
    )


def _random_batch(scenario: str, seed: int) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    row_count = 20 if scenario == "volume" else int(rng.integers(180, 241))
    first_id = int(rng.integers(0, 90_000))
    ages = np.clip(np.rint(rng.normal(38, 11, row_count)), 18, 80).astype(int)
    amounts = np.clip(rng.lognormal(np.log(900), 0.6, row_count), 5, 9_500).round(2)
    return pd.DataFrame(
        {
            "customer_id": [f"CUS-{first_id + index:05d}" for index in range(row_count)],
            "age": ages,
            "amount": amounts,
        }
    )


def batch_profile(dataframe: pd.DataFrame) -> dict[str, float]:
    """Numeric profile of the batch (report schema 1.1), scored by the platform's model."""
    profile: dict[str, float] = {}
    rows = max(len(dataframe.index), 1)
    if "customer_id" in dataframe:
        ids = dataframe["customer_id"]
        profile["null_rate.customer_id"] = float(ids.isna().sum()) / rows
        profile["duplicate_rate.customer_id"] = float(ids.dropna().duplicated().sum()) / rows
    if "age" in dataframe:
        ages = pd.to_numeric(dataframe["age"], errors="coerce").dropna()
        if len(ages):
            profile["mean.age"] = float(ages.mean())
            profile["std.age"] = float(ages.std(ddof=0))
    if "amount" in dataframe:
        amounts = pd.to_numeric(dataframe["amount"], errors="coerce").dropna()
        positive = np.log10(amounts[amounts > 0])
        if len(positive):
            profile["log10_amount.mean"] = float(positive.mean())
            profile["log10_amount.std"] = float(positive.std(ddof=0))
            profile["log10_amount.p05"] = float(np.percentile(positive, 5))
            profile["log10_amount.p95"] = float(np.percentile(positive, 95))
    return {name: round(value, 6) for name, value in profile.items()}


def validate_scenario(scenario: str, seed: int | None = None) -> dict[str, object]:
    dataframe = build_dataframe(scenario, seed)
    return validate_dataframe(dataframe, scenario=scenario)


def validate_dataframe(dataframe: pd.DataFrame, *, scenario: str) -> dict[str, object]:
    context = gx.get_context(mode="ephemeral")
    data_source = context.data_sources.add_pandas(name="dataops-demo-pandas")
    asset = data_source.add_dataframe_asset(name="customer-orders")
    batch_definition = asset.add_batch_definition_whole_dataframe("whole-dataframe")
    batch = batch_definition.get_batch(batch_parameters={"dataframe": dataframe})

    checks = [_run_check(batch, spec) for spec in _check_specs()]
    passed = sum(bool(check["success"]) for check in checks)
    failed = len(checks) - passed
    return {
        "schema_version": "1.1",
        "contract": CONTRACT,
        "scenario": scenario,
        "success": failed == 0,
        "summary": {"checks": len(checks), "passed": passed, "failed": failed},
        "checks": checks,
        "dataset": {
            "row_count": len(dataframe.index),
            "columns": list(dataframe.columns),
        },
        "profile": batch_profile(dataframe),
        "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }


def execute_quarantine_recovery(scenario: str, output: Path, seed: int | None = None) -> int:
    if scenario not in QUARANTINE_SCENARIOS:
        raise ValueError(f"Quarantine recovery does not support scenario: {scenario}")

    dataframe = build_dataframe(scenario, seed)
    valid_rows = (
        dataframe["customer_id"].notna()
        & ~dataframe["customer_id"].duplicated(keep=False)
        & dataframe["age"].between(18, 100, inclusive="both")
        & dataframe["amount"].between(0, 10_000, inclusive="both")
    )
    if scenario == "unit_shift":
        # Rules cannot see the fault; hold back the rows that look like amounts in thousands.
        valid_rows &= dataframe["amount"] >= UNIT_SHIFT_SUSPECT_BELOW
    released = dataframe.loc[valid_rows].copy()
    verification = validate_dataframe(released, scenario=f"quarantine_{scenario}")
    result = {
        "schema_version": "1.0",
        "recovery_action": "QUARANTINE",
        "source_scenario": scenario,
        "success": verification["success"],
        "rows_received": len(dataframe.index),
        "rows_quarantined": int((~valid_rows).sum()),
        "rows_released": len(released.index),
        "quality_summary": verification["summary"],
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return 0 if result["success"] else 2


def execute_pipeline(scenario: str, output: Path, seed: int | None = None) -> int:
    report = validate_scenario(scenario, seed)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    summary = report["summary"]
    print(
        f"Data quality scenario={scenario} success={str(report['success']).lower()} "
        f"passed={summary['passed']} failed={summary['failed']} report={output}"
    )
    return 0 if report["success"] else 2


def _check_specs() -> list[CheckSpec]:
    summary_result = {"result_format": "SUMMARY"}
    return [
        CheckSpec(
            check_id="schema.required_columns",
            dimension="schema",
            expectation_name="expect_table_columns_to_match_set",
            expectation=gxe.ExpectTableColumnsToMatchSet(
                column_set=EXPECTED_COLUMNS,
                exact_match=True,
                catch_exceptions=True,
                result_format=summary_result,
            ),
            expected=EXPECTED_COLUMNS,
        ),
        CheckSpec(
            check_id="completeness.customer_id",
            dimension="completeness",
            expectation_name="expect_column_values_to_not_be_null",
            expectation=gxe.ExpectColumnValuesToNotBeNull(
                column="customer_id",
                mostly=0.99,
                result_format=summary_result,
            ),
            expected={"mostly": 0.99},
        ),
        CheckSpec(
            check_id="uniqueness.customer_id",
            dimension="uniqueness",
            expectation_name="expect_column_values_to_be_unique",
            expectation=gxe.ExpectColumnValuesToBeUnique(
                column="customer_id",
                result_format=summary_result,
            ),
            expected={"mostly": 1.0},
        ),
        CheckSpec(
            check_id="validity.age_range",
            dimension="validity",
            expectation_name="expect_column_values_to_be_between",
            expectation=gxe.ExpectColumnValuesToBeBetween(
                column="age",
                min_value=18,
                max_value=100,
                result_format=summary_result,
            ),
            expected={"min_value": 18, "max_value": 100},
        ),
        CheckSpec(
            check_id="validity.amount_range",
            dimension="validity",
            expectation_name="expect_column_values_to_be_between",
            expectation=gxe.ExpectColumnValuesToBeBetween(
                column="amount",
                min_value=0,
                max_value=10_000,
                result_format=summary_result,
            ),
            expected={"min_value": 0, "max_value": 10_000},
        ),
        CheckSpec(
            check_id="volume.row_count",
            dimension="volume",
            expectation_name="expect_table_row_count_to_be_between",
            expectation=gxe.ExpectTableRowCountToBeBetween(
                min_value=100,
                max_value=1_000,
                catch_exceptions=True,
                result_format=summary_result,
            ),
            expected={"min_value": 100, "max_value": 1_000},
        ),
    ]


def _run_check(batch: Any, spec: CheckSpec) -> dict[str, object]:
    try:
        validation = batch.validate(spec.expectation)
        serialized = validation.to_json_dict()
        observed = serialized.get("result", {})
        exception = serialized.get("exception_info", {})
        if exception.get("raised_exception"):
            observed = {
                **observed,
                "exception_message": str(exception.get("exception_message", ""))[:1_000],
            }
        success = bool(validation.success)
    except Exception as exc:  # GX can raise when schema drift removes a referenced column.
        success = False
        observed = {"exception_type": type(exc).__name__, "exception_message": str(exc)[:1_000]}
    return {
        "id": spec.check_id,
        "dimension": spec.dimension,
        "success": success,
        "expectation": spec.expectation_name,
        "expected": spec.expected,
        "observed": observed,
    }
