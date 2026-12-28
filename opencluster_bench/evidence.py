"""Associate benchmark-only captures with public Tool Runs without inventing evidence."""

import json
import re
from datetime import datetime
from urllib.parse import urlsplit


def _time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _run_interval(run):
    try:
        return _time(run["startedAt"]), _time(run["finishedAt"])
    except KeyError, AttributeError, TypeError, ValueError:
        return None


def _matches_source(request, retained_text, run, integration):
    address = urlsplit(integration.get("configuration", {}).get("url", ""))
    if request["origin"] != address.scheme + "://" + address.netloc:
        return False
    arguments = run.get("arguments") or {}
    tool = run["tool"]
    parameters = request.get("parameters", {})
    if tool == "prometheus_query":
        endpoint = "/api/v1/query" if arguments.get("mode") == "instant" else "/api/v1/query_range"
        parameter, query = "query", arguments.get("query")
    elif tool == "prometheus_discover_metrics":
        endpoint = "/api/v1/label/__name__/values"
        hint = re.sub(r"([\\.+*?()|\[\]{}^$])", r"\\\1", arguments.get("hint", ""))
        query = "{__name__=~" + json.dumps(".*" + hint + ".*")
        selector = arguments.get("selector", "")
        if selector and selector[1:-1].strip():
            query += "," + selector[1:-1]
        parameter, query = "match[]", query + "}"
    elif tool == "loki_query_logs":
        endpoint, parameter, query = "/loki/api/v1/query_range", "query", arguments.get("query")
    elif tool == "tempo_search_traces":
        endpoint, parameter, query = "/api/search", "q", arguments.get("query")
    elif tool == "tempo_get_trace":
        endpoint = "/api/v2/traces/" + arguments.get("traceId", "").lower().zfill(32)
        parameter, query = "", None
    else:
        return False
    if request["path"] != address.path.rstrip("/") + endpoint:
        return False
    if parameter and parameters.get(parameter) != [query]:
        return False
    if tool == "loki_query_logs":
        if parameters.get("direction") != [arguments.get("direction", "backward")]:
            return False
        if parameters.get("limit") != [str(arguments.get("limit", 100))]:
            return False
    elif tool == "tempo_search_traces":
        if parameters.get("limit") != [str(arguments.get("limit", 20))]:
            return False
    elif tool == "prometheus_query" and arguments.get("mode") == "range":
        # The returned effective step includes source-bound clamping, even in a cut observation.
        applied = re.search(r'(?<!\\)"stepSeconds"\s*:\s*(\d+)', retained_text)
        expected_step = int(applied[1]) if applied else arguments.get("step")
        if expected_step is not None:
            try:
                if float(parameters.get("step", [""])[0]) != float(expected_step):
                    return False
            except ValueError, TypeError:
                return False
    for parameter, bound in (
        ("time", "windowUntil"),
        ("start", "windowFrom"),
        ("end", "windowUntil"),
    ):
        # Failed reads retain the Investigation window, not an applied source window.
        if run["outcome"] != "succeeded" or parameter not in parameters or bound not in run:
            continue
        try:
            observed = float(parameters[parameter][0])
            if tool == "loki_query_logs":
                observed /= 1e9
            if abs(observed - _time(run[bound])) > 0.001:
                return False
        except ValueError, TypeError:
            return False
    return True


def _subset(value, original):
    if type(value) is not type(original):
        return False
    if isinstance(value, list):
        remaining = iter(original)
        return all(
            any(
                json.dumps(item, sort_keys=True) == json.dumps(source, sort_keys=True)
                for source in remaining
            )
            for item in value
        )
    if isinstance(value, str) and value != original:
        head, marker, tail = value.partition("… [omitted] …")
        return (
            bool(marker)
            and len(head) + len(tail) < len(original)
            and original.startswith(head)
            and original.endswith(tail)
        )
    if isinstance(value, dict):
        return all(key in original and _subset(item, original[key]) for key, item in value.items())
    return value == original


def _verified_projection(run, content, retained):
    if not run.get("modelClipped"):
        return False
    try:
        model, original = json.loads(content), json.loads(retained)
    except ValueError, TypeError:
        return False
    if not isinstance(model, dict) or not isinstance(original, dict):
        return False
    if model.pop("modelClipped", False) is not True:
        return False
    original.pop("modelClipped", None)
    missing = object()
    data, full = model.pop("content", missing), original.pop("content", missing)
    for key in ("summary", "sources", "error"):
        if key not in model:
            original.pop(key, None)
    return (
        model.get("toolRunId") == run["id"]
        and model == original
        and (data is missing or _subset(data, full))
    )


def collect_results(capture_path, results, integrations, retained):
    errors = []
    records = []
    if not capture_path.exists():
        errors.append("Observation capture file is missing.")
    elif capture_path.stat().st_size > 8 * 1024 * 1024 + 128 * 1024:
        errors.append("Capture exceeded its total bound.")
    else:
        for line in capture_path.read_text(encoding="utf-8").splitlines():
            try:
                record = json.loads(line)
                if record.get("kind") == "capture_error":
                    errors.append(record["error"])
                else:
                    records.append(record)
            except json.JSONDecodeError, AttributeError, KeyError:
                errors.append("Capture contains an incomplete JSON record.")

    runs = {run["id"]: (result["id"], run) for result in results for run in result.get("runs", [])}
    retained_by_id = {view["id"]: view for view in retained}
    installations = {view["id"]: view for view in integrations.values()}
    observations: dict[str, dict] = {}
    model_calls = []
    requests = []
    for record in records:
        match record.get("kind"):
            case "request":
                requests.append(record)
            case "model_call":
                model_calls.append(record)
            case "observation":
                run_id = record.get("toolRunId")
                if run_id not in runs:
                    errors.append(f"Captured Tool Run {run_id} is missing from the public results.")
                    continue
                investigation, run = runs[run_id]
                if record.get("tool") != run["tool"]:
                    errors.append(f"Captured Tool name disagrees with Tool Run {run_id}.")
                    continue
                existing = observations.get(run_id)
                if existing:
                    if any(existing[key] != record[key] for key in ("content", "isError")):
                        errors.append(f"Conflicting model-facing results for Tool Run {run_id}.")
                    continue
                observations[run_id] = {**record, "investigationId": investigation, "requests": []}

    intervals = {
        run_id: interval
        for run_id, (_, run) in runs.items()
        if (interval := _run_interval(run)) is not None
    }
    candidates = {}
    ambiguous_ids = set()
    for index, request in enumerate(requests):
        if request.get("parameterError"):
            errors.append(request["parameterError"])
            continue
        try:
            started_at = _time(request["startedAt"])
        except KeyError, AttributeError, TypeError, ValueError:
            errors.append("Source request has no valid start time.")
            continue
        matching_intervals = {
            run_id: intervals[run_id]
            for run_id, (_, run) in runs.items()
            if run_id in intervals
            and _matches_source(
                request,
                (retained_by_id.get(run_id) or {}).get("observationText") or "",
                run,
                installations.get(run.get("integrationId"), {}),
            )
        }
        active = [
            (start, end) for start, end in matching_intervals.values() if start <= started_at <= end
        ]
        # Indistinguishable concurrent runs cannot use arrival times as identity.
        candidates[index] = [
            run_id
            for run_id, (start, end) in matching_intervals.items()
            if any(
                start <= active_end and active_start <= end for active_start, active_end in active
            )
        ]
        if len(candidates[index]) > 1:
            ambiguous_ids.update(candidates[index])
            errors.append(f"Source request is ambiguous between Tool Runs {candidates[index]}.")

    assigned = set()
    for index, ids in candidates.items():
        if len(ids) == 1 and ids[0] in observations and ids[0] not in ambiguous_ids:
            observations[ids[0]]["requests"].append(requests[index])
            assigned.add(index)

    for run_id, (investigation, run) in runs.items():
        observation = observations.get(run_id)
        if observation is None:
            errors.append(f"Model-facing result is missing for Tool Run {run_id}.")
            continue
        view = retained_by_id.get(run_id, {})
        retained_text = view.get("observationText")
        if view.get("investigationId") != investigation or retained_text is None:
            retained_status = "unavailable"
        elif run["outcome"] == "succeeded" and not observation["isError"]:
            if observation["content"] == retained_text:
                retained_status = "matched"
            elif _verified_projection(run, observation["content"], retained_text):
                retained_status = "projected"
            else:
                retained_status = "mismatch"
        elif (
            run["outcome"] == "failed"
            and observation["isError"]
            and observation["content"] == retained_text
            and retained_text.startswith("{")
        ):
            retained_status = "matched"
        elif (
            run["outcome"] == "failed"
            and observation["isError"]
            and run.get("error")
            and observation["content"] == f"{run['error']} (Tool Run {run_id})"
            and retained_text.startswith(f"[Tool Run {run_id}] {run['tool']} ")
            and retained_text.endswith(f"\nFAILED: {run['error']}\n")
        ):
            retained_status = "distinct_failure"
        else:
            retained_status = "mismatch"
        observation["retainedObservationStatus"] = retained_status
        if retained_status in ("mismatch", "unavailable"):
            errors.append(f"Retained observation {retained_status} for Tool Run {run_id}.")
        if run_id in ambiguous_ids:
            observation["requestStatus"] = "ambiguous"
        elif observation["requests"]:
            observation["requestStatus"] = "matched"
        elif run["outcome"] == "succeeded":
            observation["requestStatus"] = "unmatched"
            errors.append(f"No unambiguous source request for successful Tool Run {run_id}.")
        else:
            observation["requestStatus"] = "No matching source request was captured"

    return {
        "complete": not errors,
        "errors": errors,
        "provenance": (
            "Bounded model-facing Tool results reconciled with retained observations "
            "by Tool Run UUID. "
            "Source candidates use Integration and parameters. Overlapping indistinguishable "
            "Tool Runs are ambiguous. "
            "Model call timings and available usage cover all observed calls."
        ),
        "toolResults": [observations[run_id] for run_id in runs if run_id in observations],
        "unmatchedRequests": [
            request for index, request in enumerate(requests) if index not in assigned
        ],
        "modelCalls": sorted(model_calls, key=lambda call: call["startedAt"]),
    }
