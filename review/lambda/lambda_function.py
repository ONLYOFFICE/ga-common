import base64
import hashlib
import hmac
import json
import os
import urllib.error
import urllib.parse
import urllib.request


GITEA_URL = os.getenv("GITEA_URL", "").rstrip("/")
GITEA_TOKEN = os.getenv("GITEA_TOKEN", "")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
WORKFLOW_OWNER = os.getenv("WORKFLOW_OWNER", "ONLYOFFICE")
WORKFLOW_REPO = os.getenv("WORKFLOW_REPO", "ga-common")
WORKFLOW_ID = os.getenv("WORKFLOW_ID", "claude-review.yml")
WORKFLOW_REF = os.getenv("WORKFLOW_REF", "master")
RETURN_RUN_DETAILS = os.getenv("RETURN_RUN_DETAILS", "false").lower() == "true"

ALLOWED_ACTIONS = tuple(
    value.strip()
    for value in os.getenv("ALLOWED_ACTIONS", "opened,reopened,synchronize,synchronized").split(",")
    if value.strip()
)
ALLOWED_BASE_BRANCH_PATTERNS = tuple(
    value.strip()
    for value in os.getenv("ALLOWED_BASE_BRANCH_PATTERNS", "main,master,develop,release/*,hotfix/*").split(",")
    if value.strip()
)
ALLOWED_REPOSITORIES = tuple(
    value.strip()
    for value in os.getenv("ALLOWED_REPOSITORIES", "").split(",")
    if value.strip()
)
NOT_ALLOWED_REPOSITORIES = tuple(
    value.strip()
    for value in os.getenv("NOT_ALLOWED_REPOSITORIES", "").split(",")
    if value.strip()
)
CHECK_ONLY_REPOSITORIES = tuple(
    value.strip()
    for value in os.getenv("CHECK_ONLY_REPOSITORIES", "").split(",")
    if value.strip()
)
# Repositories reviewed on request: a push is reviewed only in a PR where the review command was used once.
ON_DEMAND_REPOSITORIES = tuple(
    value.strip()
    for value in os.getenv("ON_DEMAND_REPOSITORIES", "").split(",")
    if value.strip()
)
# Default WIP title prefixes (comma-separated string). Override with WIP_PREFIXES env var.
# Matching is case-insensitive with an alphanumeric-continuation guard: a bare prefix like "WIP"
# matches "WIP", "WIP:", "WIP - x", "WIP foo" but never "WIPe".
DEFAULT_WIP_PREFIXES = "WIP,[WIP],(WIP),Draft,[Draft],(Draft)"
# A PR comment whose first line is exactly this re-runs the review. Override with REVIEW_COMMAND env var.
DEFAULT_REVIEW_COMMAND = "/review"
# Gitea names the PR comment webhook event "pull_request_comment"; GitHub-style senders use "issue_comment".
COMMENT_EVENTS = ("issue_comment", "pull_request_comment")


def load_config():
    return {
        "gitea_url": os.getenv("GITEA_URL", GITEA_URL).rstrip("/"),
        "gitea_token": os.getenv("GITEA_TOKEN", GITEA_TOKEN),
        "webhook_secret": os.getenv("WEBHOOK_SECRET", WEBHOOK_SECRET),
        "workflow_owner": os.getenv("WORKFLOW_OWNER", WORKFLOW_OWNER),
        "workflow_repo": os.getenv("WORKFLOW_REPO", WORKFLOW_REPO),
        "workflow_id": os.getenv("WORKFLOW_ID", WORKFLOW_ID),
        "workflow_ref": os.getenv("WORKFLOW_REF", WORKFLOW_REF),
        "return_run_details": os.getenv(
            "RETURN_RUN_DETAILS",
            "true" if RETURN_RUN_DETAILS else "false",
        ).lower() == "true",
        "allowed_actions": tuple(
            value.strip()
            for value in os.getenv("ALLOWED_ACTIONS", ",".join(ALLOWED_ACTIONS)).split(",")
            if value.strip()
        ),
        "allowed_base_branch_patterns": tuple(
            value.strip()
            for value in os.getenv(
                "ALLOWED_BASE_BRANCH_PATTERNS",
                ",".join(ALLOWED_BASE_BRANCH_PATTERNS),
            ).split(",")
            if value.strip()
        ),
        "allowed_repositories": tuple(
            value.strip()
            for value in os.getenv("ALLOWED_REPOSITORIES", ",".join(ALLOWED_REPOSITORIES)).split(",")
            if value.strip()
        ),
        "not_allowed_repositories": tuple(
            value.strip()
            for value in os.getenv(
                "NOT_ALLOWED_REPOSITORIES",
                ",".join(NOT_ALLOWED_REPOSITORIES),
            ).split(",")
            if value.strip()
        ),
        "check_only_repositories": tuple(
            value.strip()
            for value in os.getenv(
                "CHECK_ONLY_REPOSITORIES",
                ",".join(CHECK_ONLY_REPOSITORIES),
            ).split(",")
            if value.strip()
        ),
        "on_demand_repositories": tuple(
            value.strip()
            for value in os.getenv(
                "ON_DEMAND_REPOSITORIES",
                ",".join(ON_DEMAND_REPOSITORIES),
            ).split(",")
            if value.strip()
        ),
        "wip_prefixes": tuple(
            value.strip()
            for value in os.getenv("WIP_PREFIXES", DEFAULT_WIP_PREFIXES).split(",")
            if value.strip()
        ),
        "review_command": os.getenv("REVIEW_COMMAND", DEFAULT_REVIEW_COMMAND).strip() or DEFAULT_REVIEW_COMMAND,
        # Logins allowed to run the review command on any pull request, not only their own.
        "review_command_users": frozenset(
            value.strip().casefold()
            for value in os.getenv("REVIEW_COMMAND_USERS", "").split(",")
            if value.strip()
        ),
    }


def response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body, ensure_ascii=False),
    }


def normalize_headers(headers):
    return {str(key).lower(): str(value) for key, value in (headers or {}).items()}


def extract_request_body(event):
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw_body = base64.b64decode(body)
        return raw_body, raw_body.decode("utf-8", errors="replace")

    raw_body = body.encode("utf-8")
    return raw_body, body


def verify_signature(raw_body, headers, webhook_secret):
    if not webhook_secret:
        return False

    lower_headers = normalize_headers(headers)
    expected_digest = hmac.new(webhook_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    expected_values = (expected_digest, "sha256=" + expected_digest)

    for header_name in ("x-gitea-signature", "x-gogs-signature", "x-hub-signature-256"):
        actual = lower_headers.get(header_name)
        if not actual:
            continue
        # compare_digest() raises TypeError on a non-ASCII str, and this value is
        # caller-controlled - encode both sides so a junk header is a 401, not a 502.
        actual_bytes = actual.strip().encode("utf-8", "surrogateescape")
        if any(hmac.compare_digest(actual_bytes, expected.encode("ascii")) for expected in expected_values):
            return True

    return False


def is_branch_allowed(branch, patterns):
    if not patterns:
        return True

    for pattern in patterns:
        if pattern.endswith("*") and branch.startswith(pattern[:-1]):
            return True
        if branch == pattern:
            return True

    return False


def is_repository_allowed(full_name, repo_name, allowed_repositories):
    if not allowed_repositories:
        return True

    return full_name in allowed_repositories or repo_name in allowed_repositories


# Case-insensitive membership in a repository list given as "repo" or "ORG/repo" entries.
def matches_repository_list(full_name, repo_name, repositories):
    repository_names = {full_name.casefold(), repo_name.casefold()}
    return any(value.casefold() in repository_names for value in repositories)


def is_work_in_progress(title, prefixes):
    if not prefixes:
        return False

    normalized = (title or "").strip().lower()
    for prefix in prefixes:
        candidate = prefix.lower()
        if not candidate or not normalized.startswith(candidate):
            continue
        # Accept when the prefix ends in punctuation (e.g. "wip:", "[wip]") or is
        # followed by end-of-title or a non-alphanumeric char, so a bare "wip"
        # matches "wip foo" / "wip" but never "wipe".
        rest = normalized[len(candidate):]
        if rest == "" or not rest[0].isalnum():
            return True
    return False


def is_wip_removal(payload, prefixes):
    # Gitea reports the previous title under changes.title.from when a title is edited.
    old_title = (((payload.get("changes") or {}).get("title")) or {}).get("from")
    pull_request = payload.get("pull_request") or {}
    new_title = pull_request.get("title")
    # Unlike the other actions, a title edit can also happen on a closed or merged PR.
    if old_title is None or pull_request.get("state") == "closed" or pull_request.get("merged"):
        return False
    return is_work_in_progress(old_title, prefixes) and not is_work_in_progress(new_title, prefixes)


def comment_ignore_reason(payload, command):
    if (payload.get("action") or "") != "created":
        return "unsupported action"
    issue = payload.get("issue") or {}
    if not (payload.get("is_pull") or issue.get("pull_request")):
        return "comment is not on a pull request"
    # The command must be the whole first line, so quoting it inside a sentence never starts a run.
    lines = ((payload.get("comment") or {}).get("body") or "").strip().splitlines()
    if not lines or lines[0].strip().casefold() != command.casefold():
        return "not a review command"
    return ""


def fetch_pull_request(config, full_name, number):
    path = f"/api/v1/repos/{urllib.parse.quote(full_name, safe='/')}/pulls/{urllib.parse.quote(str(number), safe='')}"
    request = urllib.request.Request(
        url=config["gitea_url"] + path,
        headers={
            "Authorization": "token " + config["gitea_token"],
            "Accept": "application/json",
            "User-Agent": "ga-common-claude-review-dispatch-lambda",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as result:
            return json.loads(result.read().decode("utf-8", errors="replace"))
    except Exception:
        return None


def get_repo_full_name(payload):
    repository = payload.get("repository") or {}
    full_name = repository.get("full_name") or ""
    if full_name:
        return full_name

    owner = (repository.get("owner") or {}).get("login") or repository.get("owner_name") or ""
    repo_name = repository.get("name") or ""
    if owner and repo_name:
        return f"{owner}/{repo_name}"

    return ""


def extract_dispatch_inputs(payload):
    pull_request = payload.get("pull_request") or {}
    pr_head = pull_request.get("head") or {}
    pr_base = pull_request.get("base") or {}
    full_name = get_repo_full_name(payload)

    if "/" not in full_name:
        raise ValueError("repository full_name is missing")

    org_name, repo_name = full_name.split("/", 1)
    pr_number = payload.get("number") or pull_request.get("number")
    pr_branch = pr_head.get("ref") or ""
    pr_sha = pr_head.get("sha") or ""
    base_branch = pr_base.get("ref") or ""

    missing = [
        name
        for name, value in (
            ("pr_number", pr_number),
            ("pr_branch", pr_branch),
            ("pr_sha", pr_sha),
            ("base_branch", base_branch),
        )
        if value in (None, "")
    ]
    if missing:
        raise ValueError("missing pull request fields: " + ", ".join(missing))

    return {
        "org_name": org_name,
        "repo_name": repo_name,
        "pr_number": str(pr_number),
        "pr_branch": str(pr_branch),
        "pr_sha": str(pr_sha),
        "base_branch": str(base_branch),
    }


def dispatch_workflow(config, inputs):
    workflow_id = urllib.parse.quote(config["workflow_id"], safe="")
    path = (
        f"/api/v1/repos/{config['workflow_owner']}/{config['workflow_repo']}"
        f"/actions/workflows/{workflow_id}/dispatches"
    )
    if config["return_run_details"]:
        path += "?return_run_details=true"

    url = config["gitea_url"] + path
    payload = json.dumps(
        {
            "ref": config["workflow_ref"],
            "inputs": inputs,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        url=url,
        data=payload,
        headers={
            "Authorization": "token " + config["gitea_token"],
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "ga-common-claude-review-dispatch-lambda",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=15) as result:
            body = result.read().decode("utf-8", errors="replace")
            return result.status, body
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")
        return error.code, body
    except Exception as error:
        return 599, str(error)


def lambda_handler(event, context):
    del context
    config = load_config()

    for key in ("gitea_url", "gitea_token", "webhook_secret"):
        if not config[key]:
            return response(500, {"ok": False, "error": f"Missing required env var: {key.upper()}"})

    headers = event.get("headers") or {}
    raw_body, body_text = extract_request_body(event)
    if not verify_signature(raw_body, headers, config["webhook_secret"]):
        return response(401, {"ok": False, "error": "bad signature"})

    event_name = normalize_headers(headers).get("x-gitea-event") or normalize_headers(headers).get("x-github-event")
    if event_name and event_name != "pull_request" and event_name not in COMMENT_EVENTS:
        return response(200, {"ok": True, "ignored": True, "reason": "unsupported event"})

    try:
        payload = json.loads(body_text)
    except json.JSONDecodeError:
        return response(400, {"ok": False, "error": "invalid JSON body"})

    # A review command comment re-runs the review on demand and, being explicit, also works on a WIP PR.
    force = event_name in COMMENT_EVENTS
    if force:
        reason = comment_ignore_reason(payload, config["review_command"])
        if reason:
            return response(200, {"ok": True, "ignored": True, "reason": reason})

        number = (payload.get("issue") or {}).get("number")
        pull_request = fetch_pull_request(config, get_repo_full_name(payload), number)
        if pull_request is None:
            return response(502, {"ok": False, "error": "could not fetch the pull request"})
        if pull_request.get("state") == "closed" or pull_request.get("merged"):
            return response(200, {"ok": True, "ignored": True, "reason": "pull request is closed"})
        # Only the PR author or a listed user may re-run the review: every run costs money and a comment is open to anyone.
        commenter = ((payload.get("comment") or {}).get("user") or payload.get("sender") or {}).get("login") or ""
        author = (pull_request.get("user") or {}).get("login") or ""
        allowed = commenter.casefold() == author.casefold() or commenter.casefold() in config["review_command_users"]
        if not commenter or not allowed:
            return response(200, {"ok": True, "ignored": True, "reason": "commenter is neither the pull request author nor a listed user"})
        payload ={"repository": payload.get("repository"), "number": number, "pull_request": pull_request}
    else:
        action = payload.get("action") or ""
        if action == "edited":
            # A title edit starts a review only when it removes the WIP prefix; other edits are ignored.
            if not is_wip_removal(payload, config["wip_prefixes"]):
                return response(200, {"ok": True, "ignored": True, "reason": "edit is not a WIP removal"})
        elif action not in config["allowed_actions"]:
            return response(200, {"ok": True, "ignored": True, "reason": "unsupported action", "action": action})

        pull_request = payload.get("pull_request")
        if not pull_request:
            return response(200, {"ok": True, "ignored": True, "reason": "missing pull_request"})

        if is_work_in_progress(pull_request.get("title"), config["wip_prefixes"]):
            return response(200, {"ok": True, "ignored": True, "reason": "work in progress"})

    try:
        inputs = extract_dispatch_inputs(payload)
    except ValueError as error:
        return response(400, {"ok": False, "error": str(error)})

    full_name = f"{inputs['org_name']}/{inputs['repo_name']}"
    if matches_repository_list(
        full_name,
        inputs["repo_name"],
        config["not_allowed_repositories"],
    ):
        return response(
            200,
            {"ok": True, "ignored": True, "reason": "repository explicitly not allowed"},
        )

    # Review is skipped for these repositories, but the non-ASCII comment check still runs.
    check_only = matches_repository_list(
        full_name,
        inputs["repo_name"],
        config["check_only_repositories"],
    )

    # The workflow reviews a push here only in a PR that already has a review; a review command always runs.
    on_demand = not force and not check_only and matches_repository_list(
        full_name,
        inputs["repo_name"],
        config["on_demand_repositories"],
    )

    if not is_repository_allowed(full_name, inputs["repo_name"], config["allowed_repositories"]):
        return response(200, {"ok": True, "ignored": True, "reason": "repository not allowed"})

    # A PR into any other base branch (e.g. a feature branch) is reviewed only on the explicit review command.
    manual_only = not is_branch_allowed(inputs["base_branch"], config["allowed_base_branch_patterns"])
    if manual_only and not force:
        return response(200, {"ok": True, "ignored": True, "reason": "base branch not allowed"})

    pr_url = f"{config['gitea_url']}/{full_name}/pulls/{inputs['pr_number']}"
    dispatch_inputs = {"pr_url": pr_url}
    if check_only:
        dispatch_inputs["check_only"] = "true"
    if force:
        dispatch_inputs["force"] = "true"
    if manual_only:
        dispatch_inputs["manual_only"] = "true"
    if on_demand:
        dispatch_inputs["on_demand"] = "true"
    status, body = dispatch_workflow(config, dispatch_inputs)
    if status < 200 or status >= 300:
        return response(
            502,
            {
                "ok": False,
                "error": "Gitea workflow dispatch failed",
                "gitea_status": status,
                "gitea_body": body[:2000],
            },
        )

    result = {
        "ok": True,
        "status": "dispatched",
        "repository": full_name,
        "pr_number": inputs["pr_number"],
        "check_only": check_only,
        "manual_only": manual_only,
        "on_demand": on_demand,
        "workflow": f"{config['workflow_owner']}/{config['workflow_repo']}/{config['workflow_id']}",
        "ref": config["workflow_ref"],
    }
    if body:
        try:
            result["run"] = json.loads(body)
        except json.JSONDecodeError:
            result["dispatch_body"] = body

    return response(200, result)
