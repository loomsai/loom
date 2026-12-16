"""Publish non-sensitive workflow maintenance findings from trusted hosted runs."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

_REPO = "ClickHouse/loom"
_ROOT = "/repos/" + _REPO + "/issues"
_MAIN_REF = "/repos/" + _REPO + "/git/ref/heads/main"
_BOT = "github-actions[bot]"
# These rules describe maintainability, not vulnerability or exploit claims.
_PUBLIC_RULES = {
    "anonymous-definition": "Name workflow and job definitions so audit locations are clear.",
    "superfluous-actions": "Review the action dependency and use a runner tool when equivalent.",
    "undocumented-permissions": "Document why each explicit workflow permission is needed.",
}
_MARKER = re.compile(r"<!-- loom-workflow-audit:v1 ([a-f0-9]{64}) -->")
_STATE = re.compile(r"<!-- loom-workflow-state:v1 ([a-f0-9]{64}) -->")
_TITLE = re.compile(r"\[workflow-audit:([a-f0-9]{64})\]$")


def fingerprint(rule: str, path: str) -> str:
    return hashlib.sha256(("zizmor\0" + rule + "\0" + path).encode()).hexdigest()


def public_findings(findings: object) -> dict[str, dict[str, Any]]:
    if not isinstance(findings, list) or len(findings) > 1000:
        raise ValueError("Expected at most 1000 workflow findings")
    groups: dict[str, dict[str, Any]] = {}
    for finding in findings:
        rule = finding["ident"]
        if rule not in _PUBLIC_RULES:
            continue  # Complete security findings stay in the hosted audit and Security tab.
        # One finding can mark several lines of one file, such as each undocumented permission.
        primaries = [
            item["symbolic"]["key"]["Local"]["verbatim_path"]
            for item in finding["locations"]
            if item["symbolic"]["kind"] == "Primary"
        ]
        paths = set(primaries)
        if len(paths) != 1:
            raise ValueError("Expected primary finding locations in exactly one file")
        path = paths.pop().removeprefix("./")
        parts = PurePosixPath(path).parts
        if (
            len(path) > 240
            or not re.fullmatch(r"\.github/[A-Za-z0-9_./-]+\.ya?ml", path)
            or ".." in parts
        ):
            raise ValueError("Invalid workflow finding path")
        severity = finding["determinations"]["severity"]
        confidence = finding["determinations"]["confidence"]
        if severity not in {"Informational", "Low", "Medium", "High", "Critical", "Unknown"}:
            raise ValueError("Unknown finding severity")
        if confidence not in {"Low", "Medium", "High", "Unknown"}:
            raise ValueError("Unknown finding confidence")
        # A newly severe determination is routed to security review, never a public issue.
        if severity not in {"Informational", "Low"}:
            continue
        key = fingerprint(rule, path)
        group = groups.setdefault(key, {"rule": rule, "path": path, "observations": []})
        # One observation per marked line, so adding or removing a line changes the state.
        group["observations"].extend([(severity, confidence)] * len(primaries))
    for group in groups.values():
        group["observations"].sort()
    return groups


def state_hash(group: dict[str, Any] | None) -> str:
    # Exclude commit/run/line positions, so a new run or shifted source cannot spam updates.
    return hashlib.sha256(json.dumps(group, sort_keys=True).encode()).hexdigest()


def status_body(key: str, group: dict[str, Any] | None, run_url: str) -> str:
    state = state_hash(group)
    if group is None:
        message = "This maintenance finding is absent from the current eligible audit results."
    else:
        message = (
            f"The current audit reports {len(group['observations'])} maintenance observation(s) "
            f"for `{group['rule']}` in `{group['path']}`.\n\n" + _PUBLIC_RULES[group["rule"]]
        )
    return (
        f"<!-- loom-workflow-audit:v1 {key} -->\n"
        f"<!-- loom-workflow-state:v1 {state} -->\n\n"
        "### Company or project name\n\nClickHouse\n\n"
        f"{message}\n\n"
        "This is an automated maintenance task, not a confirmed vulnerability. "
        "Review the source before changing behavior. Security-sensitive findings follow "
        "[SECURITY.md](https://github.com/ClickHouse/loom/blob/main/SECURITY.md).\n\n"
        f"[Hosted audit result]({run_url}). "
        "Automation preserves issue bodies, titles and closed decisions."
    )


def snapshot_user(author: dict[str, Any] | None) -> dict[str, Any]:
    user = dict(author or {})
    if user.get("__typename") == "Bot" and user.get("login") == "github-actions":
        user["login"] = _BOT
    return user


class ResponseTooLarge(RuntimeError):
    """The requested page exceeded the API response limit."""


class GitHub:
    """Fixed-host client with bounded calls, responses and wall time; no redirects or retries."""

    def __init__(self, token: str, expected_sha: str | None = None) -> None:
        self.token = token
        self.expected_sha = expected_sha
        self.calls = 0
        self.deadline = time.monotonic() + 180

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        if self.calls >= 40 or time.monotonic() >= self.deadline:
            raise RuntimeError("Workflow audit API budget exhausted")
        if not (
            (path.startswith(_ROOT) and method in {"GET", "POST"})
            or (path == "/graphql" and method == "POST")
            or (path == _MAIN_REF and method == "GET")
        ):
            raise ValueError("Unapproved audit API request")
        if method == "POST" and path.startswith(_ROOT) and self.expected_sha is not None:
            if self.request("GET", _MAIN_REF)["object"]["sha"] != self.expected_sha:
                raise RuntimeError("Default branch advanced before workflow issue publication")
            if self.calls >= 40 or time.monotonic() >= self.deadline:
                raise RuntimeError("Workflow audit API budget exhausted")
        self.calls += 1
        connection = http.client.HTTPSConnection("api.github.com", timeout=10)
        headers = {
            "Authorization": "Bearer " + self.token,
            "Accept": "application/vnd.github+json",
            "User-Agent": "loom-workflow-audit",
            "X-GitHub-Api-Version": "2026-03-10",
        }
        body = None if payload is None else json.dumps(payload).encode()
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            data = response.read(2 * 1024 * 1024 + 1)
            if response.status != (200 if method == "GET" or path == "/graphql" else 201):
                raise RuntimeError(f"Workflow audit API returned HTTP {response.status}; no retry")
            if len(data) > 2 * 1024 * 1024:
                raise ResponseTooLarge("Workflow audit API response exceeds budget")
            return json.loads(data)
        finally:
            connection.close()

    def issue_snapshot(self) -> list[dict[str, Any]]:
        # Fetch the latest comment with each issue, rather than one read per unchanged task.
        query = """query($cursor:String,$size:Int!,$history:Int!) {
          repository(owner:"ClickHouse",name:"loom") {
          issues(first:$size,after:$cursor,filterBy:{createdBy:"github-actions[bot]"},
                 states:[OPEN,CLOSED],orderBy:{field:CREATED_AT,direction:ASC}) {
            nodes { number title body state author {__typename login}
                    comments:timelineItems(last:$history,itemTypes:[ISSUE_COMMENT]) {
                      totalCount nodes { ... on IssueComment {
                        fullDatabaseId createdAt body author {__typename login}
                      } }
                    } }
            pageInfo {hasNextPage endCursor}
          }
        } }"""
        output: list[dict[str, Any]] = []
        cursor = None
        seen: set[str] = set()
        size = 100
        history = 100
        for _ in range(30):
            variables = {"cursor": cursor, "size": size, "history": history}
            try:
                response = self.request(
                    "POST", "/graphql", {"query": query, "variables": variables}
                )
            except ResponseTooLarge:
                if size > 1:
                    size = max(1, size // 2)
                elif history > 1:
                    history = max(1, history // 2)
                else:
                    raise
                continue
            if response.get("errors"):
                raise RuntimeError("Workflow issue snapshot query failed; no fallback")
            page = response["data"]["repository"]["issues"]
            nodes, info = page["nodes"], page["pageInfo"]
            if not isinstance(nodes, list) or len(nodes) > size:
                raise ValueError("Invalid workflow issue snapshot page")
            for issue in nodes:
                comments = issue["comments"]
                latest = comments["nodes"]
                if not isinstance(latest, list) or len(latest) > history:
                    raise ValueError("Invalid workflow issue comment window")
                output.append(
                    {
                        "number": issue["number"],
                        "title": issue["title"],
                        "body": issue["body"],
                        "state": issue["state"].lower(),
                        "user": snapshot_user(issue["author"]),
                        "comment_count": comments["totalCount"],
                        "recent_comments": [
                            {
                                "id": int(comment["fullDatabaseId"]),
                                "created_at": comment["createdAt"],
                                "body": comment["body"],
                                "user": snapshot_user(comment["author"]),
                            }
                            for comment in latest
                        ],
                    }
                )
            if info["hasNextPage"] is False:
                return output
            cursor = info["endCursor"]
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise ValueError("Invalid workflow issue snapshot cursor")
            seen.add(cursor)
            size = 100
            history = 100
        raise RuntimeError("Workflow issue snapshot pagination budget exhausted")


def managed_issues(issues: list[Any]) -> dict[str, dict[str, Any]]:
    output = {}
    for issue in issues:
        if "pull_request" in issue or issue.get("user", {}).get("login") != _BOT:
            continue
        matches = _MARKER.findall(issue.get("body") or "")
        title = _TITLE.search(issue.get("title") or "")
        if matches and title and matches[0] != title[1]:
            raise ValueError("Conflicting workflow issue identity markers")
        if not matches and title:
            matches = [title[1]]  # A human can replace the body; never overwrite it.
        if not matches:
            continue
        if len(matches) != 1 or matches[0] in output:
            raise ValueError("Ambiguous managed workflow issue; refusing duplicate publication")
        if type(issue.get("number")) is not int or issue["number"] <= 0:
            raise ValueError("Invalid managed workflow issue number")
        if issue.get("state") not in {"open", "closed"}:
            raise ValueError("Invalid managed workflow issue state")
        output[matches[0]] = issue
    return output


def publish(api: Any, groups: dict[str, dict[str, Any]], run_url: str) -> dict[str, int]:
    issues = api.issue_snapshot()
    managed = managed_issues(issues)
    counts = {"created": 0, "updated": 0, "unchanged": 0, "closed_preserved": 0, "deferred": 0}
    for key in sorted(set(groups) | set(managed)):
        group, issue = groups.get(key), managed.get(key)
        if issue is not None and issue["state"] == "closed":
            counts["closed_preserved"] += 1
            continue
        write_limit_reached = counts["created"] + counts["updated"] >= 10
        if issue is None:
            if write_limit_reached:
                counts["deferred"] += 1
                continue
            prefix = f"Review {group['rule']} in "
            suffix = f" [workflow-audit:{key}]"
            limit = 250 - len(prefix) - len(suffix)
            path = group["path"]
            if len(path) > limit:
                path = path[: limit - 3] + "..."
            title = prefix + path + suffix
            api.request("POST", _ROOT, {"title": title, "body": status_body(key, group, run_url)})
            counts["created"] += 1
            continue
        number = issue["number"]
        states = _STATE.findall(issue.get("body") or "")
        comments = issue.get("recent_comments", [])
        recent_states = []
        # Status authority follows creation, not human edits to an older bot comment.
        for comment in sorted(
            comments, key=lambda item: (datetime.fromisoformat(item["created_at"]), item["id"])
        ):
            if comment.get("user", {}).get("login") == _BOT:
                recent_states.extend(_STATE.findall(comment.get("body") or ""))
        if issue.get("comment_count", 0) > len(comments) and not recent_states:
            counts["deferred"] += 1
            continue
        states.extend(recent_states)
        # An edited initial body can erase the last observation. Keep the issue
        # quiet until a later scan can confirm the finding is absent.
        if not states and group is not None:
            counts["deferred"] += 1
            continue
        if states and state_hash(group) == states[-1]:
            counts["unchanged"] += 1
            continue
        if write_limit_reached:
            counts["deferred"] += 1
            continue
        current = api.request("GET", f"{_ROOT}/{number}")
        if current.get("state") == "closed":
            counts["closed_preserved"] += 1
            continue
        # Append a deduplicated status update; never PATCH a human-owned title or body.
        api.request(
            "POST", f"{_ROOT}/{number}/comments", {"body": status_body(key, group, run_url)}
        )
        counts["updated"] += 1
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("findings", type=Path)
    args = parser.parse_args()
    if not (
        os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("GITHUB_REPOSITORY") == _REPO
        and os.environ.get("GITHUB_EVENT_NAME") in {"push", "schedule"}
        and os.environ.get("GITHUB_REF") == "refs/heads/main"
    ):
        raise RuntimeError("Issue publication requires a trusted default-branch hosted run")
    run = os.environ["GITHUB_RUN_ID"]
    if not re.fullmatch(r"[1-9][0-9]{0,19}", run):
        raise ValueError("Invalid hosted run identifier")
    sha = os.environ["GITHUB_SHA"]
    if not re.fullmatch(r"[a-f0-9]{40}", sha):
        raise ValueError("Invalid hosted commit")
    api = GitHub(os.environ["GH_TOKEN"], expected_sha=sha)
    if api.request("GET", _MAIN_REF)["object"]["sha"] != sha:
        print("The audit commit is older than the default branch head")
        return
    if args.findings.stat().st_size > 8 * 1024 * 1024:
        raise ValueError("Workflow findings exceed input budget")
    groups = public_findings(json.loads(args.findings.read_text()))
    counts = publish(api, groups, f"https://github.com/{_REPO}/actions/runs/{run}")
    summary = "Workflow maintenance issues: " + json.dumps(counts, sort_keys=True)
    print(summary)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as output:
        output.write("## Automatic workflow maintenance issues\n\n" + summary + "\n")


if __name__ == "__main__":
    main()
