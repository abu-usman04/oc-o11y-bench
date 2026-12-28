"""Readable benchmark answers, evidence and execution diagnostics; no generated verdicts."""

import json
import re
from datetime import datetime
from html import escape
from pathlib import Path


def _block(value):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
    return "\n".join("    " + line for line in text.splitlines())


def _cell(value):
    return str(value).replace("|", "\\|").replace("\n", " ")


def _read(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def _outcome(run):
    if run["outcome"] != "succeeded":
        return "failed / not executed" if "not executed" in run.get("error", "") else "failed"
    if re.search(r"empty:|: 0 (series|names|log excerpts|traces)", run.get("summary", "")):
        return "succeeded, empty"
    return "succeeded, limited" if run.get("truncated") else "succeeded"


def _investigation(
    lines, question, result, artifacts, capture, retention_clipped, audit_lines, public_file
):
    runs = result.get("runs", [])
    native = bool(result.get("eventsUrl"))
    run_key = "id" if native else "ordinal"
    observation_key = "toolRunId" if native else "ordinal"
    observations = {
        entry[observation_key]: entry
        for entry in capture.get("toolResults", [])
        if entry["investigationId"] == result["id"] and observation_key in entry
    }

    def run_label(run_id):
        return f"`{run_id}`" if native else f"#{run_id}"

    def run_link(run_id):
        return f"[{run_label(run_id)}](#run-{result['id']}-{run_id})"

    def references(item):
        ids = (
            [ref["toolRunId"] for ref in item.get("evidenceRefs", [])]
            if native
            else item.get("runRefs", [])
        )
        return ", ".join(run_link(run_id) for run_id in ids)

    def evidence_suffix(item):
        refs = references(item)
        return f" (Evidence references: {refs})" if refs else ""

    clipped = set()
    for run in runs:
        run_id = run[run_key]
        if "modelClipped" in run:
            cut = run["modelClipped"]
        else:
            content = observations.get(run_id, {}).get("content", "")
            cut = bool(re.search(r"\[cut at \d+ bytes\]$", content))
        if cut:
            clipped.add(run_id)
    trace_details = {}
    for run_id, entry in observations.items():
        try:
            text = entry.get("content", "")
            if text.startswith("{"):
                observation = json.loads(text)
                if observation.get("toolRunId") != run_id:
                    continue
                payload = observation.get("content")
            else:
                payload = json.loads(text.partition("\nCONTENT: ")[2])
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict) or not payload.get("traceId"):
            continue
        root = next((span for span in payload.get("spans", []) if not span.get("parentId")), None)
        if root:
            trace_details[payload["traceId"]] = (
                f"{root['operation']} - {root['durationNanos'] / 1e9:.3f} s "
                f"(root service {root['service']}, Tool Run {run_link(run_id)})"
            )
    failed = sum(run["outcome"] != "succeeded" for run in runs)
    limited = sum(bool(run.get("truncated")) for run in runs)
    seen: dict[str, str | int] = {}
    repeated = []
    for run in runs:
        identity = json.dumps(
            [run.get("integrationId"), run["tool"], run.get("arguments", {})], sort_keys=True
        )
        if identity in seen:
            repeated.append(f"{run_link(run[run_key])} repeats {run_link(seen[identity])}")
        else:
            seen[identity] = run[run_key]
    usage = result.get("usage", {})
    elapsed = result.get("adapterElapsedSeconds")
    lines.extend(
        [
            "",
            "## Answer",
            "",
            "\n".join(
                "> " + line
                for line in escape(
                    result.get("summary") or "No answer was produced.", quote=False
                ).splitlines()
            ),
            "",
            "### Question",
            "",
            _block(question),
            "",
            f"Investigation: **{result['status']}**; Agent-claimed assessment: "
            f"**{result.get('conclusionStatus', 'unavailable')}**.",
            f"Tool attempts: **{len(runs)}**, including **{failed} failed/blocked** "
            f"and **{limited} limited**.",
            "Stopped by **"
            + result.get(
                "stoppedBy",
                "Agent conclusion" if result["status"] == "concluded" else "unavailable",
            )
            + "**.",
            f"Committed usage: {usage.get('inputTokens', 'unavailable')} input / "
            f"{usage.get('outputTokens', 'unavailable')} output.",
            f"Adapter observed the final result after {elapsed:.1f} seconds."
            if elapsed is not None
            else "Adapter elapsed time unavailable.",
            "Repeated Tool arguments: " + (", ".join(repeated) or "none") + ".",
            "Model-observation clipping: "
            + (
                ", ".join(run_label(run_id) for run_id in sorted(clipped))
                + ". These observations were cut by the Agent before provider submission; "
                "capture preserves that exact bounded input."
                if clipped
                else "none detected."
            ),
        ]
    )
    if (observed := result.get("publicNarrativeObservedSeconds")) is not None:
        lines.append(
            f"The adapter first observed the committed Conclusion after {observed:.1f} seconds "
            "via polling. Investigation SSE does not carry incremental narrative text."
        )
    if result.get("error"):
        lines.extend(["", "**Investigation failure:**", "", _block(result["error"])])
    lines.extend(["", "### Trace examples in the answer", ""])
    answer_text = (
        (result.get("summary") or "")
        + "\n"
        + "\n".join(finding["statement"] for finding in result.get("findings") or [])
    )
    trace_ids = list(dict.fromkeys(re.findall(r"\b[0-9a-fA-F]{32}\b", answer_text)))
    if trace_ids:
        for identifier in trace_ids:
            detail = trace_details.get(identifier)
            lines.append("- `" + identifier + "`" + (" - " + detail if detail else ""))
        lines.append(
            "These IDs were stated by the Agent; IDs appearing only in Tool search output "
            "are not added here."
        )
    elif re.search(r"trace\s*id", question, re.I):
        lines.append("**No trace ID was included in the Agent answer despite the request.**")
    else:
        lines.append("No trace example was stated or requested.")
    lines.extend(audit_lines)
    lines.extend(["", "### Findings and uncertainty", ""])
    impact = result.get("impact") or {}
    if impact.get("summary"):
        lines.append(f"- **Impact**: {impact['summary']}{evidence_suffix(impact)}")
    for finding in result.get("findings") or []:
        refs = references(finding)
        lines.append(
            f"- **{finding.get('kind', 'observation')}**: {finding['statement']} "
            f"(Evidence references: {refs or 'none'})"
        )
    for limitation in result.get("limitations") or []:
        lines.append(f"- **Limitation**: {limitation['statement']}{evidence_suffix(limitation)}")
    for hypothesis in result.get("hypotheses") or []:
        lines.append(
            f"- **Hypothesis ({hypothesis.get('status', 'unresolved')})**: "
            f"{hypothesis['statement']}{evidence_suffix(hypothesis)}"
        )
    for action in result.get("actions") or []:
        suffix = evidence_suffix(action)
        lines.append(
            f"- **Next diagnostic step**: {action['title']}. {action['verification']}{suffix}"
        )
    lines.extend(
        [
            "",
            "### Tool attempts",
            "",
            "| Run | Tool | Outcome | Purpose |",
            "| --- | --- | --- | --- |",
        ]
    )
    for run in runs:
        run_id = run[run_key]
        outcome = _outcome(run)
        if run_id in retention_clipped:
            outcome += ", retained observation shortened"
        if run_id in clipped:
            outcome += ", model observation clipped"
        lines.append(
            f"| {run_link(run_id)} | {_cell(run['tool'])} | {outcome} | "
            f"{_cell(run.get('purpose', ''))} |"
        )
    lines.extend(
        [
            "",
            "### Where these files came from",
            "",
            f"Control-plane endpoint: `GET /api/v1/investigations/{result['id']}` "
            "supplies the public Conclusion and Tool Run records.",
            (
                "Retained observations come from `GET /api/v1/tool-runs/{UUID}/observation`."
                if native
                else "This archived result uses ordinal evidence references."
            ),
            "`adapterElapsedSeconds` is added by this benchmark adapter. "
            "It is not backend telemetry.",
            "Integration configuration comes from `POST /api/v1/integrations/{id}/verify`.",
            "`backend.log` is the OpenCluster process log, not queried Loki log data.",
            "`trajectory.json` is reconstructed ATIF; it contains the Agent's recorded answer "
            "and observations, not private reasoning.",
            f"[Public result]({(artifacts / public_file).as_posix()}) · "
            f"[Actual Tool observations and HTTP metadata]"
            f"({(artifacts / 'tool-results.json').as_posix()}) · "
            f"[Application log]({(artifacts / 'backend.log').as_posix()})",
            "",
            "An instant Prometheus read has one evaluation timestamp. A selector such as `[60m]` "
            "reads the preceding hour; equal evaluation bounds do not mean an empty lookback.",
            (
                "Execution timestamps preserve stored subsecond precision; durationMs is derived "
                "from the execution interval. HTTP timing measures time to response headers."
                if any("durationMs" in run for run in runs)
                else "This legacy API rounded execution timestamps to seconds. Equal start/finish "
                "values do not prove zero duration. HTTP timing measures time to response headers."
            ),
        ]
    )
    for run in runs:
        run_id = run[run_key]
        observation = observations.get(run_id)
        lines.extend(
            [
                "",
                f'<a id="run-{result["id"]}-{run_id}"></a>',
                f"### Tool Run {run_label(run_id)}",
                "",
                f"**{run['tool']}** — {run.get('purpose', '')}",
            ]
        )
        if native:
            lines.append(
                f"Retained observation endpoint: `GET /api/v1/tool-runs/{run_id}/observation`."
            )
        if "durationMs" in run:
            lines.append(
                f"Execution: {run.get('startedAt')} to {run.get('finishedAt')}; "
                f"durationMs: {run['durationMs']}."
            )
        if run.get("windowFrom"):
            label = (
                "Evaluation at"
                if run.get("arguments", {}).get("mode") == "instant"
                else "Read window"
            )
            lines.append(
                f"{label}: {run['windowFrom']}"
                + (
                    ""
                    if label == "Evaluation at"
                    else " to " + run.get("windowUntil", "unavailable")
                )
            )
        lines.extend(["", "Arguments:", "", _block(run.get("arguments", {})), ""])
        lines.append(run.get("error") or run.get("summary") or "No result summary.")
        if run.get("sources"):
            labels = []
            for reference in run["sources"][:3]:
                parts = reference.split(":", 3)
                resource = parts[2] if len(parts) > 2 else "result"
                label = parts[0].title() + " " + resource
                if len(parts) == 4:
                    label += " `" + parts[3] + "`"
                labels.append(label)
            lines.append("Sources: " + "; ".join(labels) + ".")
            if len(run["sources"]) > 3:
                lines.append(
                    f"Plus {len(run['sources']) - 3} other sources. "
                    "Full stable references are in the public result."
                )
        if not observation:
            lines.append(
                "**Actual observation unavailable.** This attempt cannot be audited "
                "from its summary alone."
            )
            continue
        for request in observation.get("requests", []):
            lines.extend(
                [
                    "",
                    f"Endpoint: **{request['method']} {request['path']}** "
                    f"- HTTP {request.get('status', 'unavailable')}.",
                ]
            )
            if request.get("origin"):
                lines.append("Configured source: `" + request["origin"] + "`.")
            if request.get("startedAt") and request.get("headersAt"):
                started = datetime.fromisoformat(request["startedAt"].replace("Z", "+00:00"))
                headers = datetime.fromisoformat(request["headersAt"].replace("Z", "+00:00"))
                duration = (headers - started).total_seconds() * 1000
                lines.append(
                    f"HTTP timing: {request['startedAt']} to {request['headersAt']}; "
                    f"{duration:.3f} ms to response headers."
                )
            lines.extend(
                ["", "Actual request parameters:", "", _block(request.get("parameters", {}))]
            )
        if not observation.get("requests"):
            lines.append(
                "Endpoint association: " + observation.get("requestStatus", "unavailable") + "."
            )
        content = observation.get("content", "")
        if observation.get("retainedObservationStatus") == "projected":
            lines.append("Model input was reduced. Score only evidence present in this projection.")
        if observation.get("retainedObservationStatus") == "distinct_failure":
            lines.append(
                "The retained failure and model-facing error share this UUID. Their text differs."
            )
        if run_id in clipped:
            lines.append(
                "**Model observation clipped before provider submission.** "
                "This is separate from source limits and recording completeness."
            )
        lines.extend(
            [
                "",
                "Model-facing Tool result:",
                "",
                _block(content[:1800]),
            ]
        )
        if len(content) > 1800:
            lines.append(
                "Display excerpt only; the complete bounded observation "
                "is retained in tool-results.json."
            )


def write_report(job_dir: Path, model: str, *, graded: bool, harness_exit_code: int | None) -> Path:
    if harness_exit_code is None:
        previous = job_dir / "opencluster-result.md"
        match = re.search(
            r"^Harbor process exit code: (\d+)$",
            previous.read_text(encoding="utf-8") if previous.exists() else "",
            re.MULTILINE,
        )
        harness_exit_code = int(match[1]) if match else None
    trial_stats = _read(job_dir / "result.json", {}).get("stats", {})
    grading_status = (
        "Grading requested; see unchanged upstream verifier artifacts."
        if graded
        else "**Ungraded: no LLM judge verdict or benchmark pass score.**"
    )
    local_grade = _read(job_dir / "local-grading/grading_details.json", {})
    if local_grade:
        grading_status = (
            f"Local rubric verdict: **{local_grade.get('status', 'error')}**; "
            f"weighted score: {local_grade.get('score', 'unavailable')}. "
            f"Judge: {local_grade.get('grading_model', 'unavailable')}. "
            "[Criterion verdicts](local-grading/grading_details.json), "
            "[canonical truth](local-grading/truth.json), "
            "[grading route and scope](grading-context.json). "
            "Saved-answer grading does not constitute an official leaderboard submission."
        )
    lines = [
        "# OpenCluster benchmark assessment",
        "",
        "Model: " + model,
        "",
        grading_status,
        "Harbor process exit code: "
        + (str(harness_exit_code) if harness_exit_code is not None else "unavailable"),
        f"Harbor trial errors: {trial_stats.get('n_errored_trials', 'unavailable')}",
        "Execution completion, answer correctness and benchmark grading are separate outcomes.",
    ]
    if local_grade:
        lines.extend(["", "## Rubric verdicts", ""])
        for key, outcome in local_grade.items():
            if key.startswith("outcome:"):
                name = key.removeprefix("outcome:")
                lines.extend(
                    [
                        "**" + escape(name, quote=False) + ": " + _cell(outcome) + "**",
                        "",
                        _block(local_grade.get("explanation:" + name, "")),
                        "",
                    ]
                )
    audit = _read(job_dir / "fact-audit.json", {})
    audit_lines = []
    if audit:
        audit_lines.extend(
            [
                "",
                "## Independent checks",
                "",
                "Canonical facts were read from the original benchmark stack at this run's "
                "scenario clock. They are independent evidence, not a judge verdict.",
            ]
        )
        for name, score in audit.get("checks", {}).get("scores", {}).items():
            audit_lines.append(
                f"- Deterministic check: **{'passed' if score == 1 else 'failed'}** — {name}."
            )
        for note in audit.get("engineeringReview", []):
            audit_lines.append("- **Engineering review (not an upstream judge verdict)**: " + note)
        for fact in audit.get("facts", []):
            evidence = fact["evidence"]
            audit_lines.extend(
                [
                    "",
                    "**" + fact["criterion"] + "**",
                    "",
                    _block((evidence.get("error") or evidence["summary"])[:1800]),
                ]
            )
        audit_lines.append(
            "Fact displays are excerpts. "
            "[Full canonical queries and returned data](fact-audit.json)"
        )
    for logs in sorted(job_dir.glob("*/agent")):
        artifacts = logs / "artifacts"
        capture = _read(artifacts / "tool-results.json", {})
        retention_clipped = set()
        for view in _read(artifacts / "retained-observations.json", []):
            try:
                envelope = json.loads(view.get("observationText") or "null")
            except ValueError:
                continue
            if isinstance(envelope, dict) and envelope.get("retentionClipped") is True:
                retention_clipped.add(view["id"])
        calls = capture.get("modelCalls", [])
        if calls:
            available = [call["usage"] for call in calls if call.get("usage") is not None]
            input_tokens = sum(u.get("total_input_tokens") or u["input_tokens"] for u in available)
            output_tokens = sum(u["output_tokens"] for u in available)
            lines.extend(
                [
                    "",
                    f"Recorded {len(calls)} model calls, including any compaction "
                    "or structured requests made during the trial.",
                    f"Reported usage across {len(available)} calls was {input_tokens} input and "
                    f"{output_tokens} output tokens. "
                    f"Calls without usage: {len(calls) - len(available)}.",
                    f"[Per-call first provider text, terminal timing and usage]"
                    f"({(artifacts / 'tool-results.json').as_posix()}).",
                    "Provider text timing measures the model stream. Public Chat and Investigation "
                    "timings use their own API boundaries.",
                ]
            )
        if not capture.get("complete"):
            lines.extend(
                [
                    "",
                    "**Evidence capture incomplete or unavailable.**",
                    _block(capture.get("errors", ["No observation capture was exported."])),
                ]
            )
        smoke = _read(artifacts / "smoke.json", {})
        entries = smoke.get("results", [])
        if not entries and (artifacts / "investigation.json").exists():
            entries = [
                {
                    "question": (logs / "instruction.txt").read_text(encoding="utf-8"),
                    "result": _read(artifacts / "investigation.json", {}),
                }
            ]
        for entry in entries:
            _investigation(
                lines,
                entry["question"],
                entry["result"],
                artifacts.relative_to(job_dir),
                capture,
                retention_clipped,
                audit_lines,
                "smoke.json" if smoke else "investigation.json",
            )
        failure = _read(artifacts / "failure.json", {})
        if failure:
            lines.extend(["", "## Execution failure", "", _block(failure)])
    path = job_dir / "opencluster-result.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
