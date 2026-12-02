"""Run the real application through its public HTTP API; no model or Tool execution here."""

import base64
import http.client
import json
import os
import re
import secrets
import signal
import subprocess
import tempfile
import time
from datetime import datetime, timedelta
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import quote, urlsplit

from opencluster_bench.evidence import collect_results

MAX_RESPONSE_BYTES = 4 * 1024 * 1024


def artifact_path(root, name):
    return root / name if name == "trajectory.json" else root / "artifacts" / name


def write_artifact(root, name, value, known_secrets=()):
    path = artifact_path(root, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, ensure_ascii=False, indent=2)
    for secret in known_secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    path.write_text(text, encoding="utf-8")


class APIError(RuntimeError):
    def __init__(self, method, path, status):
        self.status = status
        super().__init__(f"application {method} {path}: HTTP {status}")


class API:
    def __init__(self, base_url="http://localhost:8081"):
        address = urlsplit(base_url)
        if address.scheme != "http" or address.hostname not in ("localhost", "127.0.0.1"):
            raise ValueError("the adapter API must be a local HTTP endpoint")
        if address.path or address.query or address.fragment or address.username:
            raise ValueError("the adapter API must be a local origin")
        self.base_url = base_url
        self.host = address.hostname
        self.port = address.port or 80
        self.cookie = ""

    def request(self, method, path, body=None, *, idempotency_key="", timeout=20):
        headers = {"Origin": self.base_url}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        if body is not None:
            headers["Content-Type"] = "application/json"
        if self.cookie:
            headers["Cookie"] = self.cookie

        connection = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            connection.request(
                method, "/api/v1" + path, json.dumps(body) if body is not None else None, headers
            )
            response = connection.getresponse()
            data = response.read(MAX_RESPONSE_BYTES + 1)
            if len(data) > MAX_RESPONSE_BYTES:
                raise RuntimeError("application response exceeded the adapter limit")
            if not 200 <= response.status < 300:
                raise APIError(method, path, response.status)
            cookie = SimpleCookie()
            for name, value in response.getheaders():
                if name.lower() == "set-cookie":
                    cookie.load(value)
            if "__Host-OC-SESSIONID" in cookie:
                # The application issues a Secure cookie on localhost. Python's generic
                # cookie jar rejects HTTP localhost; forward it only to this fixed origin.
                self.cookie = "__Host-OC-SESSIONID=" + cookie["__Host-OC-SESSIONID"].value
            return json.loads(data) if data else {}
        finally:
            connection.close()

    def observations(self, result):
        return [
            self.request("GET", f"/tool-runs/{quote(run['id'], safe='')}/observation")
            for run in result.get("runs", [])
        ]

    def bootstrap(self, password):
        self.request(
            "POST",
            "/auth/local/bootstrap",
            {
                "organizationName": "Benchmark",
                "email": "benchmark@example.test",
                "password": password,
            },
        )
        if not self.cookie:
            raise RuntimeError("bootstrap did not issue a session")

    def verify_integrations(self, urls):
        verified = {}
        for kind, url in urls.items():
            configuration = {"url": url}
            if kind in ("loki", "tempo"):
                configuration["auth"] = "bearer"
            created = self.request(
                "POST",
                "/integrations",
                {
                    "type": kind,
                    "name": kind.title(),
                    "configuration": configuration,
                },
            )["integration"]
            view = self.request("POST", f"/integrations/{created['id']}/verify", {})
            tools = view.get("toolAvailability", [])
            if (
                view.get("status") != "verified"
                or not tools
                or not all(tool["available"] for tool in tools)
            ):
                raise RuntimeError(f"{kind} query access was not verified")
            verified[kind] = view
        return verified


def investigate(api, instruction, start, end, *, timeout=540, poll_interval=1):
    started = time.monotonic()
    opened = api.request(
        "POST",
        "/investigations",
        {"question": instruction, "windowFrom": start, "windowUntil": end},
        idempotency_key=secrets.token_hex(16),
    )
    if not all(opened.get(key) for key in ("id", "executionId", "eventsUrl")):
        raise RuntimeError("Investigation admission did not return its identifiers")
    investigation_id = quote(opened["id"], safe="")
    path = f"/investigations/{investigation_id}"

    def collected(result):
        if result.get("id") != opened["id"]:
            raise RuntimeError("Investigation result does not match admission")
        result["executionId"] = opened["executionId"]
        result["eventsUrl"] = opened["eventsUrl"]
        elapsed = time.monotonic() - started
        result["adapterElapsedSeconds"] = elapsed
        if result.get("status") == "concluded" and result.get("summary"):
            result["publicNarrativeObservedSeconds"] = elapsed
        return result

    deadline = started + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            try:
                api.request("POST", path + "/cancel", {}, timeout=5)
            except APIError as error:
                if error.status != 409:
                    raise
            result = api.request("GET", path, timeout=5)
            result["adapterTimedOut"] = True
            return collected(result)
        try:
            result = api.request("GET", path, timeout=min(20, remaining))
        except TimeoutError:
            continue
        if result.get("status") in ("concluded", "failed", "cancelled"):
            return collected(result)
        time.sleep(min(poll_interval, max(0, deadline - time.monotonic())))


def trajectory(instruction, result, model, tool_results=()):
    captured = {
        entry["toolRunId"]: entry
        for entry in tool_results
        if entry["investigationId"] == result["id"]
    }
    steps = [{"step_id": 1, "source": "user", "message": instruction}]
    for run in result.get("runs", []):
        run_id = run["id"]
        observation = captured.get(run_id)
        call_id = observation.get("callId") if observation else None
        call_id = call_id or run_id
        recorded = {key: value for key, value in run.items() if key != "arguments"}
        recorded["contentAvailability"] = (
            "Prepared observation is retrieved separately through the authorized run endpoint."
            if "modelClipped" in run
            else "Model-facing Tool result was not captured."
        )
        steps.append(
            {
                "step_id": len(steps) + 1,
                "source": "agent",
                "message": "(tool use)",
                "timestamp": run["startedAt"],
                "tool_calls": [
                    {
                        "tool_call_id": call_id,
                        "function_name": run["tool"],
                        "arguments": run.get("arguments", {}),
                    }
                ],
                "observation": {
                    "results": [
                        {
                            "source_call_id": call_id,
                            "extra": {
                                "is_error": observation["isError"]
                                if observation
                                else run["outcome"] != "succeeded",
                                "endpointRequests": observation.get("requests", [])
                                if observation
                                else [],
                            },
                            "content": observation["content"]
                            if observation
                            else json.dumps(recorded, ensure_ascii=False),
                        }
                    ]
                },
                "extra": {
                    "reconstructedFrom": "durable Tool Run",
                    "toolRunId": run_id,
                    "replyId": observation.get("replyId") if observation else None,
                },
            }
        )
    conclusion_keys = (
        "status",
        "conclusionStatus",
        "summary",
        "impact",
        "findings",
        "hypotheses",
        "actions",
        "limitations",
        "stoppedBy",
        "error",
        "adapterTimedOut",
    )
    conclusion = {key: result[key] for key in conclusion_keys if key in result}
    steps.append(
        {
            "step_id": len(steps) + 1,
            "source": "agent",
            "message": json.dumps(conclusion, ensure_ascii=False),
        }
    )
    usage = result.get("usage", {})
    metrics = {}
    for source, target in (
        ("inputTokens", "total_prompt_tokens"),
        ("outputTokens", "total_completion_tokens"),
    ):
        if source in usage:
            metrics[target] = usage[source]
    return {
        "schema_version": "ATIF-v1.7",
        "session_id": result["id"],
        "agent": {
            "name": "opencluster",
            "version": os.environ.get("OC_BENCH_COMMIT", "unknown"),
            "model_name": model,
        },
        "steps": steps,
        "final_metrics": metrics,
        "extra": {
            "reconstructedFrom": "public Investigation and durable Tool Runs",
            "privateReasoningAvailable": False,
            "fullToolResultsAvailable": bool(captured)
            and len(captured) == len(result.get("runs", [])),
            "toolObservationScope": (
                "bounded observations as submitted to the provider adapter; "
                "no private model reasoning"
            ),
            "originalModelCallIdsAvailable": bool(captured)
            and len(captured) == len(result.get("runs", []))
            and all(entry.get("callId") for entry in captured.values()),
            "elapsedSeconds": result.get("adapterElapsedSeconds"),
        },
    }


def smoke_checks(results):
    patterns = {
        "prometheus_query": r": [1-9]\d* series, [1-9]\d* samples;",
        "loki_query_logs": r": [1-9]\d* log excerpts,",
        "tempo_search_traces": r": [1-9]\d* traces,",
        "tempo_get_trace": r", [1-9]\d* spans;",
    }
    checks = {tool: False for tool in patterns}
    for item in results:
        for run in item["result"].get("runs", []):
            tool = run["tool"]
            if tool in patterns and run["outcome"] == "succeeded" and run.get("sources"):
                checks[tool] |= bool(re.search(patterns[tool], run.get("summary", "")))
    return checks


def redacted_log(path, known_secrets, limit=65536):
    guard = max((len(secret.encode("utf-8")) for secret in known_secrets if secret), default=0)
    offset = max(0, path.stat().st_size - limit - guard)
    with path.open("rb") as source:
        source.seek(offset)
        text = source.read(limit + guard).decode("utf-8", errors="replace")
    for secret in known_secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    # Drop the guard after redaction so a read boundary cannot expose a credential suffix.
    if offset:
        text = text[guard:]
    return text[-limit:]


def main():
    instruction = Path("/app/instruction.txt").read_text(encoding="utf-8")
    output = Path("/logs/agent")
    output.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    smoke = os.environ.get("OC_BENCH_SMOKE") == "1"
    end = datetime.fromisoformat(os.environ["O11Y_SCENARIO_TIME_ISO"].replace("Z", "+00:00"))
    hours = 24 if smoke else int(os.environ.get("OC_BENCH_WINDOW_HOURS", "24"))
    start = (end - timedelta(hours=hours)).isoformat()
    until = end.isoformat()
    known_secrets: list[str] = []
    process = None
    result = None
    exit_code = 1

    def write_json(name, value):
        write_artifact(output, name, value, known_secrets)

    def stop(_signal, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    with tempfile.TemporaryDirectory(prefix="opencluster-bench-") as directory:
        private = Path(directory)
        password = secrets.token_urlsafe(40)
        seal = base64.b64encode(secrets.token_bytes(32)).decode()
        postgres_password = Path("/run/secrets/postgres_password").read_text(encoding="utf-8")
        model_key = Path("/run/opencluster/model-key").read_text(encoding="utf-8")
        known_secrets.extend(
            [password, seal, postgres_password, quote(postgres_password, safe=""), model_key]
        )
        for name, value in (
            ("seal", seal),
            (
                "dsn",
                "postgres://opencluster:"
                + quote(postgres_password, safe="")
                + "@postgres:5432/opencluster?sslmode=disable",
            ),
        ):
            path = private / name
            path.write_text(value, encoding="utf-8")
            path.chmod(0o600)
        env = os.environ.copy()
        env.update(
            {
                "OC_SERVER_ADDRESS": "127.0.0.1:8081",
                "OC_PUBLIC_URL": "http://localhost:8081",
                "OC_DATABASE_DSN_FILE": str(private / "dsn"),
                "OC_ENCRYPTION_KEY_FILE": str(private / "seal"),
                "OC_AI_API_KEY_FILE": "/run/opencluster/model-key",
                "OC_AI_PROVIDER": os.environ["OC_BENCH_PROVIDER"],
                "OC_AI_MODEL": os.environ["OC_BENCH_MODEL"],
                "OC_INVESTIGATION_WORKERS": "1",
                "OC_LOG_LEVEL": "debug",
                "OC_BENCH_CAPTURE_FILE": str(private / "capture.jsonl"),
            }
        )
        log_path = private / "backend.log"
        try:
            with log_path.open("wb") as log:
                subprocess.run(
                    ["/app/migration"],
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=60,
                    check=True,
                )
                process = subprocess.Popen(
                    ["/app/controlplane"], env=env, stdout=log, stderr=subprocess.STDOUT
                )
            ready_deadline = time.monotonic() + 60
            while True:
                if process.poll() is not None:
                    raise RuntimeError("OpenCluster exited before readiness")
                connection = http.client.HTTPConnection("localhost", 8081, timeout=1)
                try:
                    connection.request("GET", "/readyz")
                    response = connection.getresponse()
                    if response.status == 200:
                        break
                except OSError:
                    pass
                finally:
                    connection.close()
                if time.monotonic() >= ready_deadline:
                    raise TimeoutError("OpenCluster readiness timed out")
                time.sleep(0.2)
            api = API()
            api.bootstrap(password)
            known_secrets.append(api.cookie.partition("=")[2])
            verified = api.verify_integrations(
                {
                    kind: os.environ[kind.upper() + "_URL"]
                    for kind in ("prometheus", "loki", "tempo")
                }
            )
            write_json("integrations.json", verified)
            if smoke:
                questions = (
                    "Use Prometheus to query count(http_requests_total) as an instant query. "
                    "Report whether it returned actual metric data.",
                    'Read a few Loki log excerpts matching {job=~".+"} in this window. '
                    "Report whether actual timestamped log lines were returned.",
                    "Search Tempo for a few traces using {} in this window. Retrieve one of the "
                    "returned trace IDs with tempo_get_trace. Report whether spans were returned.",
                )
                results = []
                for question in questions:
                    result = investigate(
                        api,
                        question,
                        start,
                        until,
                        timeout=min(150, max(0, 540 - (time.monotonic() - started))),
                    )
                    results.append({"question": question, "result": result})
                checks = smoke_checks(results)
                passed = all(checks.values()) and all(
                    item["result"]["status"] == "concluded"
                    and not item["result"].get("adapterTimedOut")
                    for item in results
                )
                instruction = questions[-1]
                exit_code = 0 if passed else 1
            else:
                result = investigate(
                    api,
                    instruction,
                    start,
                    until,
                    timeout=max(0, 540 - (time.monotonic() - started)),
                )
                exit_code = (
                    0
                    if result["status"] == "concluded" and not result.get("adapterTimedOut")
                    else 1
                )
            write_json("investigation.json", result)
            completed = [item["result"] for item in results] if smoke else [result]
            retained = [
                view for investigation in completed for view in api.observations(investigation)
            ]
            write_json("retained-observations.json", retained)
            captured = collect_results(private / "capture.jsonl", completed, verified, retained)
            write_json("tool-results.json", captured)
            if smoke:
                passed = passed and captured["complete"]
                write_json("smoke.json", {"passed": passed, "checks": checks, "results": results})
                exit_code = 0 if passed else 1
            artifact_path(output, "capture.jsonl").write_text(
                redacted_log(
                    private / "capture.jsonl", known_secrets, limit=8 * 1024 * 1024 + 131072
                )
                if (private / "capture.jsonl").exists()
                else "",
                encoding="utf-8",
            )
            if not captured["complete"]:
                exit_code = 1
                write_json(
                    "failure.json",
                    {"error": "Evidence capture incomplete", "details": captured["errors"]},
                )
            write_json(
                "trajectory.json",
                trajectory(
                    instruction,
                    result,
                    os.environ["OC_BENCH_PROVIDER"] + "/" + os.environ["OC_BENCH_MODEL"],
                    captured["toolResults"],
                ),
            )
        except (Exception, KeyboardInterrupt) as error:
            write_json("failure.json", {"error": type(error).__name__ + ": " + str(error)})
        finally:
            if process and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            capture_path = private / "capture.jsonl"
            exported_capture = artifact_path(output, "capture.jsonl")
            if capture_path.exists() and not exported_capture.exists():
                exported_capture.parent.mkdir(parents=True, exist_ok=True)
                exported_capture.write_text(
                    redacted_log(capture_path, known_secrets, limit=8 * 1024 * 1024 + 131072),
                    encoding="utf-8",
                )
            if log_path.exists():
                artifact_path(output, "backend.log").parent.mkdir(parents=True, exist_ok=True)
                artifact_path(output, "backend.log").write_text(
                    redacted_log(log_path, known_secrets), encoding="utf-8"
                )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
