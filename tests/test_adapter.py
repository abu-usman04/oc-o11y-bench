import json
import threading
import time
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from opencluster_bench.runtime import API, investigate, trajectory

TOOL_RUN_ID = "6c13cac9-6ca6-4dde-bc54-c8a22186d591"
OTHER_TOOL_RUN_ID = "c9285db1-f69f-431c-bb9b-ba6305918c5a"


@contextmanager
def application(*, status="concluded", delay=0, outcome="succeeded", cancellation_conflict=False):
    requests = []
    conclusion = {
        "id": "investigation-1",
        "status": status,
        "summary": "5xx share is 2%.",
        "conclusionStatus": "supported_explanation",
        "findings": [{"statement": "2%", "evidenceRefs": [{"toolRunId": TOOL_RUN_ID}]}],
        "usage": {"inputTokens": 120, "outputTokens": 30},
        "createdAt": "2026-10-28T10:00:00Z",
        "concludedAt": "2026-10-28T10:00:02Z",
        "runs": [
            {
                "id": TOOL_RUN_ID,
                "tool": "prometheus_query",
                "arguments": {"query": "test"},
                "outcome": outcome,
                "summary": "retained value=0.02",
                "sources": ["prometheus:source-1:instant"],
                "truncated": False,
                "windowFrom": "2026-10-28T09:00:00Z",
                "windowUntil": "2026-10-28T10:00:00Z",
                "startedAt": "2026-10-28T10:00:00Z",
                "finishedAt": "2026-10-28T10:00:01Z",
            }
        ],
    }

    if status == "failed":
        conclusion.pop("summary")
        conclusion.pop("conclusionStatus")
        conclusion["findings"] = None
        conclusion["error"] = "a finding cites unavailable prior evidence"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.respond()

        def do_POST(self):
            self.respond()

        def respond(self):
            size = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(size)) if size else None
            requests.append((self.command, self.path, dict(self.headers), body))
            if self.command == "GET":
                time.sleep(delay)
            cancelling = self.command == "POST" and self.path.endswith("/cancel")
            self.send_response(409 if cancelling and cancellation_conflict else 200)
            if self.path.endswith("/bootstrap"):
                self.send_header(
                    "Set-Cookie", "__Host-OC-SESSIONID=session-secret; Path=/; Secure; HttpOnly"
                )
                reply = {"bootstrapped": True}
            elif self.path.endswith("/observation"):
                reply = {
                    "investigationId": "investigation-1",
                    "id": TOOL_RUN_ID,
                    "observationText": (
                        f"[Tool Run {TOOL_RUN_ID}] prometheus_query {{}}\nCONTENT: 0.02"
                    ),
                }
            elif self.command == "POST" and self.path == "/api/v1/investigations":
                reply = {
                    "id": "investigation-1",
                    "executionId": "execution-1",
                    "eventsUrl": "/api/v1/investigations/investigation-1/events",
                }
            elif self.path == "/api/v1/integrations":
                reply = {"integration": {"id": body["type"]}}
            elif self.path.endswith("/verify"):
                reply = {
                    "status": "verified",
                    "toolAvailability": [{"tool": "query", "available": True}],
                }
            else:
                reply = conclusion
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            try:
                self.wfile.write(json.dumps(reply).encode())
            except BrokenPipeError, ConnectionResetError, ConnectionAbortedError:
                pass

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield API(f"http://127.0.0.1:{server.server_port}"), requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class AdapterTest(unittest.TestCase):
    def test_integrations_use_normal_creation_verification_and_availability(self):
        with application() as (api, requests):
            api.bootstrap("temporary strong admin password")
            verified = api.verify_integrations(
                {
                    "prometheus": "http://stack:9090",
                    "loki": "http://stack:3100",
                    "tempo": "http://stack:3200",
                }
            )
        self.assertEqual(set(verified), {"prometheus", "loki", "tempo"})
        created = [r[3] for r in requests if r[1] == "/api/v1/integrations"]
        self.assertEqual(
            created[1]["configuration"], {"url": "http://stack:3100", "auth": "bearer"}
        )
        self.assertEqual(
            created[2]["configuration"], {"url": "http://stack:3200", "auth": "bearer"}
        )
        self.assertEqual(sum(r[1].endswith("/verify") for r in requests), 3)

    def test_read_deadline_still_cancels_and_collects_the_investigation(self):
        with application(status="running", delay=0.1) as (api, requests):
            result = investigate(
                api, "Question", "2026-10-28T09:00:00Z", "2026-10-28T10:00:00Z", timeout=0.02
            )
        self.assertEqual(result["id"], "investigation-1")
        self.assertTrue(result["adapterTimedOut"])
        self.assertTrue(any(r[1].endswith("/cancel") for r in requests))

    def test_timeout_cancels_collects_and_reports_elapsed_time(self):
        with application(status="running") as (api, requests):
            result = investigate(
                api, "Question", "2026-10-28T09:00:00Z", "2026-10-28T10:00:00Z", timeout=0
            )
        self.assertTrue(result["adapterTimedOut"])
        self.assertGreaterEqual(result["adapterElapsedSeconds"], 0)
        self.assertTrue(any(r[1].endswith("/investigation-1/cancel") for r in requests))
        self.assertTrue(
            json.loads(trajectory("Question", result, "model")["steps"][-1]["message"])[
                "adapterTimedOut"
            ]
        )

    def test_timeout_collects_the_committed_result_when_cancellation_conflicts(self):
        with application(cancellation_conflict=True) as (api, requests):
            result = investigate(
                api, "Question", "2026-10-28T09:00:00Z", "2026-10-28T10:00:00Z", timeout=0
            )
        self.assertTrue(result["adapterTimedOut"])
        self.assertEqual(result["id"], "investigation-1")
        self.assertEqual(result["executionId"], "execution-1")
        self.assertEqual(result["status"], "concluded")
        self.assertEqual(
            [(method, path) for method, path, *_ in requests],
            [
                ("POST", "/api/v1/investigations"),
                ("POST", "/api/v1/investigations/investigation-1/cancel"),
                ("GET", "/api/v1/investigations/investigation-1"),
            ],
        )

    def test_prepared_case_keeps_upstream_question_and_grader(self):
        import tomllib
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from opencluster_bench.__main__ import prepare_task

        root = Path(__file__).resolve().parents[1]
        upstream = root / "upstream" / "o11y-bench"
        with TemporaryDirectory() as directory:
            task = prepare_task(upstream, Path(directory), "promql-error-rate")
            metadata = tomllib.loads((task / "task.toml").read_text())
            self.assertNotIn("mcp_servers", metadata["environment"])
            self.assertEqual(metadata["verifier"]["timeout_sec"], 600)
            self.assertIn("full 60-minute window", (task / "instruction.md").read_text())
            for name in ("judge.py", "verifier.py", "checks.py", "facts.py"):
                self.assertEqual(
                    (task / "tests" / "grading" / name).read_bytes(),
                    (upstream / "grading" / name).read_bytes(),
                )
            self.assertEqual(
                (task / "environment" / "docker-compose.yaml").read_bytes(),
                (upstream / "environment" / "docker-compose.yaml").read_bytes(),
            )

    def test_complete_export_is_readable_by_the_unchanged_upstream_parser(self):
        import asyncio
        import os
        import shutil
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from unittest.mock import patch

        from grading.transcript_parser import parse_transcript
        from harbor.models.agent.context import AgentContext

        from opencluster_bench.agent import OpenClusterAgent
        from opencluster_bench.runtime import write_artifact

        with application() as (api, _):
            result = investigate(api, "Question", "2026-10-28T09:00:00Z", "2026-10-28T10:00:00Z")
        with TemporaryDirectory() as directory:
            source, logs = Path(directory) / "container", Path(directory) / "host"
            write_artifact(source, "trajectory.json", trajectory("Question", result, "test/model"))
            write_artifact(source, "investigation.json", result)
            write_artifact(source, "integrations.json", {"numericValues": [1, 2]})
            write_artifact(source, "failure.json", {"error": "test-secret"}, ["test-secret"])

            async def upload_file(**_):
                pass

            async def execute(**_):
                return SimpleNamespace(return_code=0)

            async def download_file(*, source_path, target_path):
                self.assertTrue(source_path.startswith("/logs/agent/"), source_path)
                shutil.copy2(source / source_path.removeprefix("/logs/agent/"), target_path)

            environment = SimpleNamespace(
                upload_file=upload_file, exec=execute, download_file=download_file
            )
            with patch.dict(os.environ, {"OC_BENCH_COMMIT": "test-commit"}):
                asyncio.run(
                    OpenClusterAgent(logs_dir=logs).run("Question", environment, AgentContext())
                )
            transcript = parse_transcript(logs)
            self.assertEqual(json.loads(transcript.final_answer())["summary"], "5xx share is 2%.")
            self.assertEqual([p.name for p in logs.glob("*.json")], ["trajectory.json"])
            self.assertTrue((logs / "artifacts/investigation.json").exists())
            self.assertNotIn("test-secret", (logs / "artifacts/failure.json").read_text())

    def test_failed_tool_runs_remain_errors_for_the_upstream_grader(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from grading.transcript_parser import parse_transcript
        from harbor.models.trajectories import Trajectory

        with application(status="failed", outcome="failed") as (api, _):
            result = investigate(
                api, "Question", "2026-10-28T09:00:00Z", "2026-10-28T10:00:00Z", timeout=2
            )
        document = trajectory("Question", result, "test/model")
        Trajectory.model_validate(document)
        with TemporaryDirectory() as directory:
            path = Path(directory)
            (path / "trajectory.json").write_text(json.dumps(document))
            transcript = parse_transcript(path)
        failures = [
            item for message in transcript.messages for item in (message.tool_results or [])
        ]
        self.assertTrue(failures[0].is_error)
        self.assertEqual(json.loads(transcript.final_answer())["status"], "failed")

    def test_bounded_diagnostics_do_not_export_a_cut_credential(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from opencluster_bench.runtime import redacted_log

        secret = "api-key-that-must-never-be-exported"
        with TemporaryDirectory() as directory:
            path = Path(directory) / "backend.log"
            path.write_text("prefix-" * 20 + secret + "x" * 50, encoding="utf-8")
            exported = redacted_log(path, [secret], limit=60)
        self.assertNotIn("exported", exported)
        self.assertNotIn(secret, exported)
        self.assertLessEqual(len(exported), 60)

    def test_ungraded_report_explains_evidence_endpoints_and_missing_trace_example(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from opencluster_bench.report import write_report
        from opencluster_bench.runtime import write_artifact

        with application() as (api, _):
            result = investigate(api, "Question", "2026-10-28T09:00:00Z", "2026-10-28T10:00:00Z")
        result["runs"][0]["arguments"] = {"query": "test[60m]", "mode": "instant"}
        result["runs"][0]["windowFrom"] = result["runs"][0]["windowUntil"]
        result["runs"].append(
            {
                "id": OTHER_TOOL_RUN_ID,
                "tool": "tempo_get_trace",
                "arguments": {"traceId": "0123"},
                "outcome": "failed",
                "error": "Trace not available",
                "truncated": True,
            }
        )
        capture = {
            "complete": True,
            "errors": [],
            "toolResults": [
                {
                    "investigationId": "investigation-1",
                    "toolRunId": TOOL_RUN_ID,
                    "callId": "real-call-1",
                    "content": (
                        f"[Tool Run {TOOL_RUN_ID}] prometheus_query {{}}\n"
                        'CONTENT: {"series":[{"value":"0.02"}]}'
                    ),
                    "requests": [
                        {
                            "method": "POST",
                            "path": "/api/v1/query",
                            "status": 200,
                            "parameters": {"query": ["test[60m]"]},
                            "startedAt": "2026-10-28T10:00:01.123456Z",
                            "headersAt": "2026-10-28T10:00:01.126456Z",
                        }
                    ],
                }
            ],
        }
        with TemporaryDirectory() as directory:
            job = Path(directory)
            logs = job / "trial-1/agent"
            logs.mkdir(parents=True)
            (logs / "instruction.txt").write_text(
                "What share returned 5xx? Include a trace id if possible."
            )
            write_artifact(logs, "investigation.json", result)
            write_artifact(logs, "tool-results.json", capture)
            (job / "fact-audit.json").write_text(
                json.dumps(
                    {
                        "facts": [
                            {
                                "criterion": "Expected share",
                                "evidence": {"summary": "0.02", "error": None},
                            }
                        ]
                    }
                )
            )
            report = write_report(job, "z-ai/glm-5.1", graded=False, harness_exit_code=1).read_text(
                encoding="utf-8"
            )
        for expected in (
            "Ungraded",
            "Harbor process exit code: 1",
            "5xx share is 2%.",
            "Findings",
            "Tool attempts",
            "Evidence references",
            "No trace ID was included in the Agent answer",
            "/api/v1/investigations/investigation-1",
            "POST /api/v1/query",
            "3.000 ms to response headers",
            "0.02",
            "Evaluation at",
            "[60m]",
            "Trace not available",
            "120",
            "30",
        ):
            self.assertIn(expected, report)
        self.assertIn(f"#run-investigation-1-{TOOL_RUN_ID}", report)
        self.assertIn(f"/api/v1/tool-runs/{TOOL_RUN_ID}/observation", report)
        self.assertLess(report.index("## Answer"), report.index("## Independent checks"))
        self.assertLess(report.index("## Independent checks"), report.index("### Tool attempts"))
        self.assertNotIn('"summary": "5xx share', report)
        self.assertNotIn("Full Tool-result content is not persisted", report)

    def test_uuid_reconciles_failed_model_text_without_claiming_retained_equality(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from opencluster_bench.evidence import collect_results

        run = {
            "id": TOOL_RUN_ID,
            "tool": "prometheus_query",
            "integrationId": "prom-1",
            "arguments": {"query": "test", "mode": "instant"},
            "outcome": "failed",
            "error": "The Integration Tool did not complete",
            "startedAt": "2026-10-28T10:00:01Z",
            "finishedAt": "2026-10-28T10:00:02Z",
        }
        record = {
            "kind": "observation",
            "toolRunId": TOOL_RUN_ID,
            "replyId": "reply-1",
            "callId": "native-call",
            "tool": "prometheus_query",
            "content": f"The Integration Tool did not complete (Tool Run {TOOL_RUN_ID})",
            "isError": True,
        }
        retained = {
            "id": TOOL_RUN_ID,
            "investigationId": "investigation-1",
            "observationText": (
                f"[Tool Run {TOOL_RUN_ID}] prometheus_query "
                '{"mode":"instant","query":"test"}\nFAILED: The Integration Tool did not complete\n'
            ),
        }
        result = {"id": "investigation-1", "runs": [run]}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "capture.jsonl"
            path.write_text(json.dumps(record), encoding="utf-8")
            data = collect_results(path, [result], {}, [retained])
            self.assertTrue(data["complete"], data["errors"])
            entry = data["toolResults"][0]
            self.assertEqual(entry["retainedObservationStatus"], "distinct_failure")
            self.assertNotEqual(retained["observationText"], entry["content"])
            self.assertEqual(entry["content"], record["content"])
            exported = trajectory("Question", result, "model", data["toolResults"])
            step = exported["steps"][1]
            self.assertEqual(step["tool_calls"][0]["tool_call_id"], "native-call")
            self.assertEqual(step["extra"]["replyId"], "reply-1")
            self.assertEqual(step["observation"]["results"][0]["content"], record["content"])
            self.assertTrue(step["observation"]["results"][0]["extra"]["is_error"])
            self.assertTrue(exported["extra"]["fullToolResultsAvailable"])

    def test_text_projection_keeps_both_ends_and_distinguishes_null(self):
        from opencluster_bench.evidence import _verified_projection

        run = {"modelClipped": True, "id": TOOL_RUN_ID}
        source = {"toolRunId": TOOL_RUN_ID, "content": {"text": "head private tail"}}
        projected = {"toolRunId": TOOL_RUN_ID, "modelClipped": True}
        for content, expected in [
            ({"text": "head… [omitted] …tail"}, True),
            ({"text": "head… [omitted] …invented"}, False),
            ({"text": "head"}, False),
            (None, False),
        ]:
            result = json.dumps({**projected, "content": content})
            self.assertEqual(_verified_projection(run, result, json.dumps(source)), expected)
        self.assertTrue(_verified_projection(run, json.dumps(projected), json.dumps(source)))

    def test_native_observations_distinguish_verified_projection_from_changed_data(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from opencluster_bench.evidence import collect_results

        run = {
            "id": TOOL_RUN_ID,
            "tool": "prometheus_query",
            "outcome": "succeeded",
            "modelClipped": True,
        }
        result = {"id": "incident", "runs": [run]}
        original = {"toolRunId": TOOL_RUN_ID, "content": {"series": [1, 2, 3]}}
        view = {
            "id": TOOL_RUN_ID,
            "investigationId": "incident",
            "observationText": json.dumps(original),
        }
        record = {
            "kind": "observation",
            "toolRunId": TOOL_RUN_ID,
            "tool": run["tool"],
            "isError": False,
        }
        with TemporaryDirectory() as directory:
            path = Path(directory) / "capture.jsonl"
            for series, status in [
                ([1, 3], "projected"),
                ([3, 1], "mismatch"),
                ([1, 9], "mismatch"),
            ]:
                projected = {**original, "modelClipped": True, "content": {"series": series}}
                record["content"] = json.dumps(projected)
                path.write_text(json.dumps(record), encoding="utf-8")
                data = collect_results(path, [result], {}, [view])
                self.assertEqual(data["toolResults"][0]["retainedObservationStatus"], status)
                self.assertFalse(data["complete"])  # No matching source request.
            run.update(outcome="failed", error="unavailable")
            record.update(
                isError=True, content=json.dumps({"toolRunId": TOOL_RUN_ID, "error": "unavailable"})
            )
            view["observationText"] = record["content"]
            path.write_text(json.dumps(record), encoding="utf-8")
            data = collect_results(path, [result], {}, [view])
            self.assertTrue(data["complete"], data["errors"])

    def test_concurrent_identical_requests_are_reported_as_ambiguous(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from opencluster_bench.evidence import collect_results

        arguments = {"query": '{job="orders"}', "limit": 10, "direction": "forward"}
        runs, records, retained = [], [], []
        for index, run_id in enumerate((TOOL_RUN_ID, OTHER_TOOL_RUN_ID)):
            runs.append(
                {
                    "id": run_id,
                    "tool": "loki_query_logs",
                    "integrationId": "loki-1",
                    "arguments": arguments,
                    "outcome": "succeeded",
                    "startedAt": f"2026-10-28T10:00:01.{index}Z",
                    "finishedAt": f"2026-10-28T10:00:02.{1 - index}Z",
                }
            )
            content = (
                f"[Tool Run {run_id}] loki_query_logs " + json.dumps(arguments) + "\nCONTENT: {}"
            )
            retained.append(
                {"id": run_id, "investigationId": "investigation", "observationText": content}
            )
            records.append(
                {
                    "kind": "observation",
                    "toolRunId": run_id,
                    "replyId": "reply-1",
                    "callId": f"call-{index}",
                    "tool": "loki_query_logs",
                    "content": content,
                    "isError": False,
                }
            )
        for received in ("2026-10-28T10:00:01.9Z", "2026-10-28T10:00:01.7Z"):
            records.append(
                {
                    "kind": "request",
                    "origin": "http://loki:3100",
                    "method": "GET",
                    "path": "/loki/api/v1/query_range",
                    "status": 200,
                    "startedAt": "2026-10-28T10:00:01.5Z",
                    "headersAt": received,
                    "parameters": {
                        "query": [arguments["query"]],
                        "limit": ["10"],
                        "direction": ["forward"],
                    },
                }
            )
        integrations = {"loki": {"id": "loki-1", "configuration": {"url": "http://loki:3100"}}}
        results = [{"id": "investigation", "runs": runs}]
        with TemporaryDirectory() as directory:
            capture = Path(directory) / "capture.jsonl"
            capture.write_text("\n".join(json.dumps(record) for record in reversed(records)))
            ambiguous = collect_results(capture, results, integrations, retained)
            self.assertFalse(ambiguous["complete"])
            self.assertTrue(any("ambiguous" in error for error in ambiguous["errors"]))
            self.assertEqual(len(ambiguous["unmatchedRequests"]), 2)
            for entry in ambiguous["toolResults"]:
                self.assertEqual(entry["requestStatus"], "ambiguous")
                self.assertEqual(entry["requests"], [])
                self.assertEqual(entry["retainedObservationStatus"], "matched")

            # The runs still overlap even when each request starts outside their shared interval.
            # Arrival time cannot serve as an identity for either identical request.
            runs[0]["finishedAt"] = "2026-10-28T10:00:02.0Z"
            runs[1]["finishedAt"] = "2026-10-28T10:00:02.1Z"
            records[-2]["startedAt"] = "2026-10-28T10:00:01.05Z"
            records[-1]["startedAt"] = "2026-10-28T10:00:02.05Z"
            records[-1]["headersAt"] = "2026-10-28T10:00:02.06Z"
            capture.write_text("\n".join(json.dumps(record) for record in reversed(records)))
            ambiguous = collect_results(capture, results, integrations, retained)
            self.assertFalse(ambiguous["complete"])
            self.assertEqual(len(ambiguous["unmatchedRequests"]), 2)
            self.assertTrue(
                all(entry["requestStatus"] == "ambiguous" for entry in ambiguous["toolResults"])
            )

            runs[1]["arguments"] = {**arguments, "direction": "backward"}
            records[-1]["parameters"] = {**records[-1]["parameters"], "direction": ["backward"]}
            capture.write_text("\n".join(json.dumps(record) for record in reversed(records)))
            unique = collect_results(capture, results, integrations, retained)
            self.assertTrue(unique["complete"], unique["errors"])
            self.assertEqual(
                [
                    entry["requests"][0]["parameters"]["direction"]
                    for entry in unique["toolResults"]
                ],
                [["forward"], ["backward"]],
            )

    def test_failed_investigation_report_exposes_the_actual_failure(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from opencluster_bench.report import write_report
        from opencluster_bench.runtime import write_artifact

        with application(status="failed") as (api, _):
            result = investigate(api, "Question", "2026-10-28T09:00:00Z", "2026-10-28T10:00:00Z")
        with TemporaryDirectory() as directory:
            job = Path(directory)
            logs = job / "trial/agent"
            logs.mkdir(parents=True)
            (logs / "instruction.txt").write_text("Question")
            (job / "result.json").write_text(json.dumps({"stats": {"n_errored_trials": 1}}))
            write_artifact(logs, "investigation.json", result)
            report = write_report(job, "model", graded=False, harness_exit_code=0).read_text(
                encoding="utf-8"
            )
        self.assertIn("a finding cites unavailable prior evidence", report)
        self.assertIn("Harbor trial errors: 1", report)
        self.assertNotIn("stopped by: **Agent conclusion**", report)

    def test_report_names_trace_operation_and_separates_model_clipping(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from opencluster_bench.report import write_report
        from opencluster_bench.runtime import write_artifact

        trace_id = "0" * 31 + "1"
        with application() as (api, _):
            result = investigate(api, "Question", "2026-10-28T09:00:00Z", "2026-10-28T10:00:00Z")
        result["summary"] = f"Representative trace: {trace_id}"
        result["runs"][0].update(modelClipped=True, durationMs=1.25)
        result["runs"].append(
            {
                "id": OTHER_TOOL_RUN_ID,
                "tool": "tempo_get_trace",
                "outcome": "succeeded",
                "arguments": {"traceId": trace_id},
            }
        )
        capture = {
            "complete": True,
            "toolResults": [
                {
                    "investigationId": "investigation-1",
                    "toolRunId": TOOL_RUN_ID,
                    "content": (
                        f"[Tool Run {TOOL_RUN_ID}] prometheus_query {{}}\n"
                        'CONTENT: {"names":["retained"]}'
                    ),
                    "requests": [],
                },
                {
                    "investigationId": "investigation-1",
                    "toolRunId": OTHER_TOOL_RUN_ID,
                    "content": json.dumps(
                        {
                            "toolRunId": OTHER_TOOL_RUN_ID,
                            "content": {
                                "traceId": trace_id,
                                "spans": [
                                    {
                                        "service": "webapp",
                                        "operation": "GET /api/products",
                                        "durationNanos": 15220816638,
                                    }
                                ],
                            },
                        }
                    ),
                    "requests": [],
                },
            ],
        }
        with TemporaryDirectory() as directory:
            job = Path(directory)
            logs = job / "trial/agent"
            logs.mkdir(parents=True)
            (logs / "instruction.txt").write_text("Include a trace id if possible.")
            write_artifact(logs, "investigation.json", result)
            write_artifact(logs, "tool-results.json", capture)
            write_artifact(
                logs,
                "retained-observations.json",
                [
                    {
                        "id": OTHER_TOOL_RUN_ID,
                        "observationText": json.dumps({"retentionClipped": True}),
                    }
                ],
            )
            (job / "local-grading").mkdir()
            (job / "local-grading/grading_details.json").write_text(
                json.dumps(
                    {
                        "status": "failed",
                        "score": 0.5,
                        "grading_model": "judge",
                        "rubric_passed": 0,
                        "outcome:Root cause": "not_stated",
                        "explanation:Root cause": "Mechanism was not established.",
                    }
                )
            )
            report = write_report(job, "model", graded=False, harness_exit_code=0).read_text(
                encoding="utf-8"
            )
        examples = report.split("### Trace examples in the answer", 1)[1].split("### Findings", 1)[
            0
        ]
        self.assertIn("GET /api/products", examples)
        self.assertIn(trace_id, examples)
        self.assertIn("model observation clipped", report)
        self.assertIn("retained observation shortened", report)
        self.assertIn("durationMs", report)
        self.assertNotIn("Public execution timestamps are rounded", report)
        self.assertNotIn("Evidence capture incomplete", report)
        self.assertIn("Local rubric verdict: **failed**", report)
        self.assertIn("Mechanism was not established.", report)
        self.assertIn("local-grading/grading_details.json", report)
        self.assertNotIn("no LLM judge verdict", report)

    def test_smoke_report_links_all_investigations_to_the_full_smoke_record(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from opencluster_bench.report import write_report
        from opencluster_bench.runtime import write_artifact

        with application() as (api, _):
            result = investigate(api, "Question", "2026-10-28T09:00:00Z", "2026-10-28T10:00:00Z")
        with TemporaryDirectory() as directory:
            job = Path(directory)
            logs = job / "trial/agent"
            logs.mkdir(parents=True)
            second = {**result, "id": "investigation-2"}
            write_artifact(
                logs,
                "smoke.json",
                {
                    "results": [
                        {"question": "First", "result": result},
                        {"question": "Second", "result": second},
                    ]
                },
            )
            write_artifact(logs, "investigation.json", second)
            report = write_report(job, "model", graded=False, harness_exit_code=0).read_text(
                encoding="utf-8"
            )
        self.assertEqual(report.count("[Public result](trial/agent/artifacts/smoke.json)"), 2)
        self.assertNotIn("[Public result](trial/agent/artifacts/investigation.json)", report)

    def test_openrouter_grading_uses_native_anthropic_endpoint_without_exporting_key(self):
        import os
        from unittest.mock import patch

        from opencluster_bench.grade import configure_judge

        with patch.dict(os.environ, {}, clear=True):
            model, context = configure_judge(
                {"model": {"provider": "openrouter", "api_key": "test-secret"}}
            )
            self.assertEqual(model, "anthropic/claude-haiku-5.5@high")
            self.assertEqual(os.environ["ANTHROPIC_BASE_URL"], "https://openrouter.ai/api")
            self.assertEqual(os.environ["ANTHROPIC_AUTH_TOKEN"], "test-secret")
            self.assertEqual(os.environ["ANTHROPIC_API_KEY"], "")
            self.assertNotIn("test-secret", str(context))
        with self.assertRaisesRegex(ValueError, "OpenRouter"):
            configure_judge({"model": {"provider": "anthropic", "api_key": "test-secret"}})

    def test_regrading_preserves_saved_execution_and_engineering_review(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from opencluster_bench.grade import update_report

        with TemporaryDirectory() as directory:
            job = Path(directory)
            (job / "opencluster-result.md").write_text("Harbor process exit code: 7\n")
            (job / "fact-audit.json").write_text(
                json.dumps({"engineeringReview": ["Pool exhaustion is unproven."], "facts": []})
            )
            update_report(job, {"provider": "openrouter", "model": "model"}, [], [])
            audit = json.loads((job / "fact-audit.json").read_text())
            report = (job / "opencluster-result.md").read_text()
        self.assertEqual(audit["engineeringReview"], ["Pool exhaustion is unproven."])
        self.assertIn("Harbor process exit code: 7", report)

    def test_grading_rejects_dirty_or_unpinned_executing_source_before_reading_keys(self):
        from unittest.mock import patch

        from opencluster_bench.__main__ import BENCH_COMMIT
        from opencluster_bench.grade import main

        for values in (["wrong-commit"], [BENCH_COMMIT, "modified"]):
            with patch("opencluster_bench.grade.git_value", side_effect=values):
                with patch("opencluster_bench.grade.configure_judge") as configure:
                    with self.assertRaisesRegex(ValueError, "clean and pinned"):
                        main()
                    configure.assert_not_called()

    def test_benchmark_capture_gate_rejects_incomplete_evidence_and_failure(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from opencluster_bench.__main__ import verify_capture

        with TemporaryDirectory() as directory:
            job = Path(directory)
            artifacts = job / "trial" / "agent" / "artifacts"
            artifacts.mkdir(parents=True)
            trial_result = {
                "n_total_trials": 1,
                "stats": {
                    "n_completed_trials": 1,
                    "n_errored_trials": 0,
                    "n_cancelled_trials": 0,
                    "n_running_trials": 0,
                    "n_pending_trials": 0,
                },
            }
            result_path = job / "result.json"
            result_path.write_text(json.dumps(trial_result), encoding="utf-8")
            (artifacts / "smoke.json").write_text(json.dumps({"passed": True}))
            (artifacts / "tool-results.json").write_text(
                json.dumps({"complete": False, "errors": ["ambiguous evidence"]})
            )
            with self.assertRaisesRegex(RuntimeError, "evidence capture is incomplete"):
                verify_capture(job, smoke=True)
            with self.assertRaisesRegex(RuntimeError, "evidence capture is incomplete"):
                verify_capture(job, smoke=False)

            (artifacts / "tool-results.json").write_text(json.dumps({"complete": True}))
            (artifacts / "failure.json").write_text(json.dumps({"error": "capture failed"}))
            with self.assertRaisesRegex(RuntimeError, "benchmark runtime failed"):
                verify_capture(job, smoke=True)

            (artifacts / "failure.json").unlink()
            verify_capture(job, smoke=True)

            trial_result["stats"]["n_errored_trials"] = 1
            result_path.write_text(json.dumps(trial_result), encoding="utf-8")
            for smoke in (True, False):
                with self.assertRaisesRegex(RuntimeError, "one successful trial"):
                    verify_capture(job, smoke=smoke)

            result_path.unlink()
            with self.assertRaisesRegex(RuntimeError, "one successful trial"):
                verify_capture(job, smoke=True)

    def test_no_grade_cli_does_not_require_a_judge_key(self):
        import subprocess
        import sys
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            config = Path(directory) / "config.toml"
            config.write_text(
                '[model]\nprovider="openrouter"\nname="z-ai/glm-5.1"\n'
                'api_key="test-only-never-sent"\n[run]\ncontrolplane_commit="invalid"\n',
                encoding="utf-8",
            )
            command = [
                sys.executable,
                "-m",
                "opencluster_bench",
                "promql-error-rate",
                "--config",
                str(config),
            ]
            ungraded = subprocess.run([*command, "--no-grade"], capture_output=True, text=True)
            graded = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(ungraded.returncode, 1)
        self.assertIn("controlplane_commit must be a full Git commit SHA", ungraded.stderr)
        self.assertIn("fill grading.anthropic_api_key", graded.stderr)

    def test_exact_question_window_session_and_honest_public_trajectory(self):
        with application() as (api, requests):
            api.bootstrap("temporary strong admin password")
            result = investigate(
                api,
                "What overall share returned 5xx?",
                "2026-10-28T09:00:00Z",
                "2026-10-28T10:00:00Z",
                timeout=2,
            )
            retained = api.observations(result)
        self.assertEqual(
            retained,
            [
                {
                    "investigationId": "investigation-1",
                    "id": TOOL_RUN_ID,
                    "observationText": (
                        f"[Tool Run {TOOL_RUN_ID}] prometheus_query {{}}\nCONTENT: 0.02"
                    ),
                }
            ],
        )
        bootstrap = next(r for r in requests if r[1].endswith("/bootstrap"))
        self.assertNotIn("Authorization", bootstrap[2])
        reads = [r for r in requests if r[1].endswith("/observation")]
        self.assertEqual(len(reads), 1)
        self.assertEqual(reads[0][1], f"/api/v1/tool-runs/{TOOL_RUN_ID}/observation")
        self.assertEqual(reads[0][2]["Cookie"], "__Host-OC-SESSIONID=session-secret")
        self.assertNotIn("observationText", result["runs"][0])
        submitted = next(r for r in requests if r[0] == "POST" and r[1] == "/api/v1/investigations")
        self.assertTrue(submitted[2]["Idempotency-Key"])
        self.assertEqual(result["executionId"], "execution-1")
        self.assertEqual(result["eventsUrl"], "/api/v1/investigations/investigation-1/events")
        self.assertEqual(
            submitted[3],
            {
                "question": "What overall share returned 5xx?",
                "windowFrom": "2026-10-28T09:00:00Z",
                "windowUntil": "2026-10-28T10:00:00Z",
            },
        )
        self.assertEqual(submitted[2]["Cookie"], "__Host-OC-SESSIONID=session-secret")
        self.assertEqual(submitted[2]["Origin"], api.base_url)
        exported = trajectory("What overall share returned 5xx?", result, "test/model")
        self.assertEqual(exported["final_metrics"]["total_prompt_tokens"], 120)
        self.assertEqual(exported["final_metrics"]["total_completion_tokens"], 30)
        final = exported["steps"][-1]
        self.assertEqual(json.loads(final["message"])["summary"], "5xx share is 2%.")
        self.assertNotIn("tool_calls", final)
        observation = exported["steps"][1]["observation"]["results"][0]["content"]
        self.assertIn("retained value=0.02", observation)
        self.assertEqual(exported["steps"][1]["extra"]["toolRunId"], TOOL_RUN_ID)
        self.assertFalse(exported["extra"]["fullToolResultsAvailable"])
        self.assertNotIn("session-secret", json.dumps(exported))


if __name__ == "__main__":
    unittest.main()
