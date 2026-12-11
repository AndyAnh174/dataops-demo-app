"""Local demo of the customer-orders pipeline against a running DataOps Platform.

Runs the `data-quality` stage of dataops.yaml the way the CI runner does, but on this machine,
and reports every run with the platform's one-file client (ops/dataops/dataops-cli.py):

    warmup  40 clean runs, so the platform stores 40 normal batch profiles for the project.
            Then train the project's anomaly model on the platform host and restart it:
            python -m dataops_control_plane.anomaly_cli train --provider github \\
                --project-ref AndyAnh174/dataops-demo-app --out models
    demo    four runs that show every path of the platform:
            #41  clean batch                       -> 6/6 checks pass, model agrees, SUCCESS
            #42  10 customer ids missing           -> Great Expectations fails -> QUARANTINE
            #43  25 % of amounts sent in thousands -> 6/6 checks pass, the model holds the batch
                                                      (gate exit 3) -> QUARANTINE
            #44  upstream order export times out   -> RCA SOURCE_TIMEOUT -> RETRY

A small HTTP server plays the recovery job behind DATAOPS_RECOVERY_WEBHOOK_URL: it checks the
HMAC signature, really re-runs or quarantines the batch with the pipeline code, and reports the
re-test with `dataops-cli verify`.

    cd data_pipeline
    DATAOPS_URL=http://localhost:8000 DATAOPS_TOKEN=<project token> \\
    DATAOPS_RECOVERY_WEBHOOK_SECRET=<same as the platform> \\
    uv run python ../scripts/local_demo.py demo
"""

import argparse
import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("TQDM_DISABLE", "1")  # Great Expectations progress bars
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "data_pipeline"))
from dataops_demo_pipeline.pipeline import (  # noqa: E402
    execute_pipeline,
    execute_quarantine_recovery,
)

CLI = ROOT / "ops" / "dataops" / "dataops-cli.py"
WORKFLOW = "CI/CD with DataOps telemetry"
# Must equal the repository of the project created on the console (the token is bound to it).
PROJECT_REF = os.environ.get("DATAOPS_PROJECT_REF", "").strip() or "AndyAnh174/dataops-demo-app"
RUN_ID_BASE = 50_000_000_000
MAX_SKEW_SECONDS = 300


def say(message: str) -> None:
    print(time.strftime("%H:%M:%S"), message, flush=True)


class Run:
    """One CI run: its own workspace and the variables GitHub Actions would export."""

    def __init__(self, workdir: Path, number: int, workflow: str = WORKFLOW) -> None:
        self.number = number
        self.workspace = workdir / f"run-{number}"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.env = {
            **os.environ,
            "DATAOPS_PROVIDER": "github",
            "DATAOPS_PROJECT_REF": PROJECT_REF,
            "GITHUB_WORKFLOW": workflow,
            "GITHUB_RUN_ID": str(RUN_ID_BASE + number),
            "GITHUB_RUN_NUMBER": str(number),
            "GITHUB_SHA": hashlib.sha1(f"dataops-demo-{number}".encode()).hexdigest(),
            "GITHUB_REF_NAME": "main",
            "PYTHONIOENCODING": "utf-8",
        }

    @property
    def external_id(self) -> str:
        return f"{self.env['GITHUB_WORKFLOW']}#{self.env['GITHUB_RUN_ID']}"

    def open(self, quiet: bool = False) -> None:
        """`event RUNNING`; stop the demo when the platform did not accept the run."""
        output = self._run_cli(("event", "RUNNING"), None)
        if not (self.workspace / ".dataops-run-id").exists():
            raise SystemExit(
                f"The platform did not accept run #{self.number} for {PROJECT_REF}.\n"
                f"{output.strip()}\n"
                "Check DATAOPS_URL and DATAOPS_TOKEN, and that the project's repository on the "
                f"console is exactly {PROJECT_REF} (provider GitHub Actions); otherwise set "
                "DATAOPS_PROJECT_REF to the repository you entered there."
            )
        if not quiet:
            self._print(output)

    def cli(self, *args: str, env: dict | None = None, quiet: bool = False) -> int:
        result = self._completed(args, env)
        if not quiet:
            self._print(result.stdout + result.stderr)
        return result.returncode

    def _run_cli(self, args: tuple[str, ...], env: dict | None) -> str:
        result = self._completed(args, env)
        return result.stdout + result.stderr

    @staticmethod
    def _print(output: str) -> None:
        for line in output.splitlines():
            if line.startswith("dataops"):
                print("           " + line, flush=True)

    def _completed(self, args, env: dict | None) -> subprocess.CompletedProcess:
        return subprocess.run(  # noqa: S603 - fixed interpreter and CLI path
            [sys.executable, str(CLI), *args],
            cwd=self.workspace,
            env={**self.env, **(env or {})},
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    def write(self, name: str, text: str) -> Path:
        path = self.workspace / name
        path.write_text(text, encoding="utf-8")
        return path

    def data_quality(self, scenario: str, seed: int, *, gate: bool, quiet: bool = False) -> int:
        """`data-quality` stage of dataops.yaml followed by the platform's anomaly gate."""
        report = self.workspace / "data-quality-report.json"
        code = (
            execute_pipeline(scenario, report, seed)
            if not quiet
            else _silent(execute_pipeline, scenario, report, seed)
        )
        args = ["report", str(report)] + (["--gate"] if gate else [])
        gate_code = self.cli(*args, quiet=quiet)
        return code or gate_code


def _silent(function, *args):
    with open(os.devnull, "w", encoding="utf-8") as sink:
        stdout, sys.stdout = sys.stdout, sink
        try:
            return function(*args)
        finally:
            sys.stdout = stdout


class RecoveryJob(BaseHTTPRequestHandler):
    """Plays the `DataOps Recovery` workflow behind DATAOPS_RECOVERY_WEBHOOK_URL."""

    secret: bytes
    workdir: Path
    batches: dict[str, tuple[str, int]] = {}
    done: list = []

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        timestamp = self.headers.get("X-DataOps-Timestamp", "")
        expected = (
            "sha256=" + hmac.new(self.secret, f"{timestamp}.".encode() + body, "sha256").hexdigest()
        )
        fresh = timestamp.isdigit() and abs(time.time() - int(timestamp)) < MAX_SKEW_SECONDS
        if not fresh or not hmac.compare_digest(
            expected, self.headers.get("X-DataOps-Signature", "")
        ):
            say("recovery job: rejected a webhook with a bad signature")
            self.send_response(401)
            self.end_headers()
            return
        self.send_response(202)
        self.end_headers()
        threading.Thread(target=self.recover, args=(json.loads(body),), daemon=True).start()

    def recover(self, request: dict) -> None:
        action = request["recovery_action"]
        source = request["source_run"]
        scenario, seed = self.batches.get(source, ("none", 0))
        say(f"recovery job: {action} for {source} (batch scenario {scenario}, seed {seed})")
        job = Run(self.workdir, 900 + len(self.done), workflow="DataOps Recovery")
        if action == "QUARANTINE":
            output = job.workspace / "recovery-verification.json"
            code = _silent(execute_quarantine_recovery, scenario, output, seed)
            details = json.loads(output.read_text(encoding="utf-8"))
            say(
                f"recovery job: quarantined {details['rows_quarantined']} of "
                f"{details['rows_received']} rows, released batch re-tested "
                f"{details['quality_summary']['passed']}/{details['quality_summary']['checks']}"
            )
        else:  # RETRY: run the pipeline again; the upstream export answers this time
            output = job.workspace / "data-quality-report.json"
            code = _silent(execute_pipeline, "none", output, seed)
            report = json.loads(output.read_text(encoding="utf-8"))
            details = {"action": action, "re_test": report["summary"]}
            say(f"recovery job: retry re-tested {report['summary']['passed']}/6 checks")
        status = "PASSED" if code == 0 else "FAILED"
        sent = job.cli(
            "verify",
            "--status",
            status,
            "--details",
            json.dumps(details),
            env={
                "INCIDENT_ID": request["incident_id"],
                "ATTEMPT_ID": request["attempt_id"],
                "IDEMPOTENCY_KEY": request["idempotency_key"],
                "EXTERNAL_REFERENCE": request["external_reference"],
            },
        )
        self.done.append((action, source, status, sent))

    def log_message(self, *args) -> None:
        return


def warmup(workdir: Path, runs: int) -> int:
    say(f"warm-up: {runs} clean runs of {PROJECT_REF} so the platform learns its normal batches")
    failed = 0
    for number in range(1, runs + 1):
        run = Run(workdir, number)
        run.open(quiet=True)
        code = run.data_quality("none", seed=number, gate=False, quiet=True)
        run.cli(
            "event", "SUCCESS" if code == 0 else "FAILED", "--stage", "data-quality", quiet=True
        )
        failed += code != 0
        if number % 10 == 0:
            say(f"warm-up: {number}/{runs} runs reported")
    say(
        "warm-up done. Train the model on the platform host, then restart it:\n"
        "    python -m dataops_control_plane.anomaly_cli train --provider github "
        f"--project-ref {PROJECT_REF} --out <models dir>"
    )
    return 1 if failed else 0


def demo(workdir: Path, listen: str, first: int, wait_minutes: float) -> int:
    host, port = listen.rsplit(":", 1)
    RecoveryJob.secret = os.environ["DATAOPS_RECOVERY_WEBHOOK_SECRET"].encode()
    RecoveryJob.workdir = workdir
    server = ThreadingHTTPServer((host, int(port)), RecoveryJob)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    say(f"recovery job listening on http://{listen}")

    def start(number: int, title: str) -> Run:
        say(f"--- run #{number}: {title}")
        run = Run(workdir, number)
        run.open()
        return run

    plan = [
        ("clean batch of customer orders", "none"),
        ("10 customer ids missing in the export", "null_rate"),
        ("25 % of order amounts sent in thousands", "unit_shift"),
        ("upstream order export times out", "timeout"),
    ]
    for offset, (title, scenario) in enumerate(plan):
        number = first + offset
        run = start(number, title)
        if scenario == "timeout":
            log = run.write(
                "data-quality.log",
                "Downloading orders export https://orders.example/api/export?date=today\n"
                "ERROR urllib3.exceptions.ReadTimeoutError: upstream order export timed out "
                "after 30 s\n",
            )
            RecoveryJob.batches[run.external_id] = ("none", number)
            run.cli("logs", str(log), "--stage", "data-quality")
            run.cli("event", "FAILED", "--stage", "data-quality")
            continue
        RecoveryJob.batches[run.external_id] = (scenario, number)
        code = run.data_quality(scenario, seed=number, gate=True)
        say(f"data-quality stage exit code {code} (2 = rule failed, 3 = held by the model)")
        if code:
            reason = "anomaly model held the batch" if code == 3 else "data contract checks failed"
            log = run.write("data-quality.log", f"ERROR data-quality gate: {reason}\n")
            run.cli("logs", str(log), "--stage", "data-quality")
        run.cli("event", "FAILED" if code else "SUCCESS", "--stage", "data-quality")

    say("waiting for the platform: RCA -> policy -> recovery job -> verification")
    deadline = time.monotonic() + wait_minutes * 60
    while len(RecoveryJob.done) < 3 and time.monotonic() < deadline:
        time.sleep(1)
    server.shutdown()
    for action, source, status, sent in RecoveryJob.done:
        say(f"recovered {source}: {action}, re-test {status}, callback exit {sent}")
    return 0 if len(RecoveryJob.done) == 3 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("mode", choices=["warmup", "demo"])
    parser.add_argument("--runs", type=int, default=40, help="warm-up runs")
    parser.add_argument("--first", type=int, default=41, help="first demo run number")
    parser.add_argument("--listen", default="127.0.0.1:9099", help="recovery webhook address")
    parser.add_argument("--wait-minutes", type=float, default=5)
    parser.add_argument("--workdir", type=Path, default=None)
    args = parser.parse_args()
    for name in ("DATAOPS_URL", "DATAOPS_TOKEN"):
        if not os.environ.get(name):
            parser.error(f"set {name}")
    if args.mode == "demo" and not os.environ.get("DATAOPS_RECOVERY_WEBHOOK_SECRET"):
        parser.error("set DATAOPS_RECOVERY_WEBHOOK_SECRET (same value as the platform)")
    workdir = args.workdir or Path(tempfile.mkdtemp(prefix="dataops-demo-"))
    if args.mode == "warmup":
        return warmup(workdir, args.runs)
    return demo(workdir, args.listen, args.first, args.wait_minutes)


if __name__ == "__main__":
    sys.exit(main())
