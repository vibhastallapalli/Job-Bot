"""Search Exa's hosted MCP endpoint for public posting URLs."""

import json
import re

import requests

from modules.jobs.jobs_health import Blocked, RATE_LIMIT

URL = "https://mcp.exa.ai/mcp"
DEFAULT_QUERIES = [
    f"site:{domain} {role} {term}"
    for domain in ("job-boards.greenhouse.io", "jobs.lever.co", "jobs.ashbyhq.com",
                   "jobs.smartrecruiters.com")
    for role, term in (("software", "intern summer 2027"), ("data", "co-op 2027"),
                       ('"machine learning"', "intern summer 2027"), ("quant", "intern summer 2027"))
]
_URL_LINE = re.compile(r"^URL:[ \t]*(https?://\S+)", re.MULTILINE)


def _result(response, request_id):
    if response.status_code != 200:
        raise ValueError(f"Unexpected Exa MCP HTTP status {response.status_code}")
    body = response.text
    if body.lstrip().startswith("{"):
        messages = [response.json()]
    else:
        messages, data = [], []
        for line in body.splitlines() + [""]:
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
            elif not line and data:
                messages.append(json.loads("\n".join(data)))
                data.clear()

    for message in messages:
        if message.get("id") == request_id:
            result = message.get("result")
            error = message.get("error")
            if isinstance(error, dict):
                error = error.get("message")
            if isinstance(result, dict) and result.get("isError"):
                error = json.dumps(result.get("content", []))
            if isinstance(error, str) and (RATE_LIMIT.search(error) or re.search(r"\bquota\b", error, re.I)):
                raise Blocked("Exa MCP reported a rate limit or quota error")
            if "error" in message or not isinstance(result, dict) or result.get("isError"):
                raise ValueError("Exa MCP returned an RPC or tool error")
            return result
    raise ValueError("Exa MCP response did not contain the requested result")


def search_urls(run, queries, key):
    if not queries:
        return
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if key:
        headers["x-api-key"] = key

    initialized = run.request(requests.post, URL, expect_json=False, count_request=False,
                              headers=headers, json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "job-bot", "version": "0.1"},
        },
    })
    _result(initialized, 1)
    session = initialized.headers.get("mcp-session-id")
    if not session:
        raise ValueError("Exa MCP omitted the session ID")
    headers = {**headers, "mcp-session-id": session}
    run.request(requests.post, URL, expect_json=False, count_request=False, headers=headers,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    for request_id, query in enumerate(queries, 2):
        try:
            response = run.request(requests.post, URL, expect_json=False, headers=headers, json={
                "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                "params": {"name": "web_search_exa", "arguments": {"query": query, "numResults": 10}},
            })
        finally:
            run.est_cost = round(run.counts["requested"] * 0.004, 6) if key else 0
        for item in _result(response, request_id).get("content", []):
            for url in _URL_LINE.findall(item.get("text") or ""):
                run.counts["returned"] += 1
                yield url
