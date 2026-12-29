#!/usr/bin/env python3
"""pin-watchdog-tools.py check: checks the signing keys and moving downloads the repositories pin (see .gitea/pin-watchdog.json).

For every check the expected values are read from the pinning file on the branch Renovate targets in that repository; the live files are
downloaded and compared: the set of primary key fingerprints, revocation and expiry (warning within expiryWarningDays), a usable signing key,
and SHA-256 where pinned. Prints a report; writes the problems (one per line) to the file named by WATCHDOG_REPORT and exits 1 when there are any.
Environment: GITEA_HOST, GITEA_TOKEN (read access to the pinning repositories), optional WATCHDOG_CONFIG, WATCHDOG_REPORT.
"""
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads(Path(os.environ.get("WATCHDOG_CONFIG") or ROOT / "pin-watchdog.json").read_text(encoding="utf-8"))
GITEA_HOST = os.environ.get("GITEA_HOST", "")
GITEA_TOKEN = os.environ.get("GITEA_TOKEN", "")
NOW = datetime.datetime.now(datetime.timezone.utc)
WARN_DAYS = int(CONFIG.get("expiryWarningDays", 60))


def gitea(path, raw=False):
    """GET on the Gitea API; the token only ever goes to GITEA_HOST."""
    url = f"https://{GITEA_HOST}/api/v1/{path}"
    # An explicit check, not an assert (python -O drops those); hostnames compared normalised, so a port or capitals in GITEA_HOST still match
    if urllib.parse.urlparse(url).hostname != urllib.parse.urlparse(f"https://{GITEA_HOST}").hostname:
        raise ValueError(f"refusing to send the Gitea token to {url}")
    request = urllib.request.Request(url, headers={"Authorization": f"token {GITEA_TOKEN}"})
    with urllib.request.urlopen(request, timeout=60) as response:
        data = response.read()
    return data.decode("utf-8") if raw else json.loads(data)


def download(url):
    """Public download without credentials."""
    request = urllib.request.Request(url, headers={"User-Agent": "pin-watchdog"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read()


_branches = {}


def target_branch(repository):
    """Same choice as the Renovate workflow: newest dotted release/* or hotfix/* (hotfix wins a tie), else develop, else the default branch."""
    if repository not in _branches:
        names, page = [], 1
        while True:
            batch = gitea(f"repos/{repository}/branches?limit=50&page={page}")
            if not batch:
                break
            names += [branch["name"] for branch in batch]
            page += 1
        best = None
        for name in names:
            match = re.match(r"^(release|hotfix)/v?([0-9]+(?:\.[0-9]+)+)", name)
            if match:
                key = (tuple(int(part) for part in match.group(2).split(".")), match.group(1) == "hotfix")
                best = max(best or (key, name), (key, name))
        _branches[repository] = best[1] if best else ("develop" if "develop" in names else gitea(f"repos/{repository}")["default_branch"])
    return _branches[repository]


def pinned(pin, groups=1):
    """Every match of the pin's regex in its file on the target branch: values (groups=1) or (variant, value) pairs (groups=2)."""
    branch = target_branch(pin["repository"])
    text = gitea(f"repos/{pin['repository']}/raw/{urllib.parse.quote(pin['file'])}?ref={urllib.parse.quote(branch)}", raw=True)
    matches = [match.groups() if groups == 2 else match.group(1) for match in re.finditer(pin["regex"], text)]
    where = f"{pin['repository']}@{branch}:{pin['file']}"
    if not matches:
        raise LookupError(f"pin not found in {where} (regex {pin['regex']})")
    return matches, where


def fingerprints_of(value):
    """Fingerprints in a pinned string: several full ones separated by spaces, or one written in gpg's space-separated groups of four."""
    compact = "".join(value.split())
    if not compact or len(compact) % 40:
        raise LookupError(f"pinned value {value!r} is not a list of 40-digit fingerprints")
    return [compact[index:index + 40] for index in range(0, len(compact), 40)]


def primary_keys(blob):
    """Primary keys of an OpenPGP blob: fingerprint, validity flag, expiry, and whether it or a subkey can still sign."""
    # A relative home in the working directory also suits the MSYS gpg of Git for Windows, for a local run
    with tempfile.TemporaryDirectory(dir=".", prefix=".gnupg-") as home:
        result = subprocess.run(["gpg", "--homedir", os.path.relpath(home), "--batch", "--show-keys", "--with-colons", "--fixed-list-mode"],
                                input=blob, capture_output=True)
        if result.returncode != 0:
            raise RuntimeError(f"gpg cannot read the key: {result.stderr.decode('utf-8', 'replace').strip()[:300]}")
        output = result.stdout.decode("utf-8", "replace")
    keys, current, last = [], None, None
    for line in output.splitlines():
        fields = line.split(":")
        if fields[0] in ("pub", "sub"):
            expires = datetime.datetime.fromtimestamp(int(fields[6]), datetime.timezone.utc) if fields[6] else None
            usable = fields[1] not in ("r", "e") and (expires is None or expires > NOW) and "s" in fields[11]
            last = {"validity": fields[1], "expires": expires, "can_sign": usable}
            if fields[0] == "pub":
                current = dict(last, fingerprint=None, signing=usable)
                keys.append(current)
            elif current is not None and usable:
                current["signing"] = True
        elif fields[0] == "fpr" and last is not None and current is not None and current["fingerprint"] is None:
            current["fingerprint"] = fields[9]
    return keys


def check_gpg(check, expected, urls, where):
    problems = []
    blob = b"".join(download(url) for url in urls)
    keys = primary_keys(blob)
    live = sorted(key["fingerprint"] for key in keys)
    if live != sorted(expected):
        problems.append(f"{check['name']}: the primary keys at {', '.join(urls)} are {' '.join(live) or 'none'}, {where} pins {' '.join(sorted(expected))}")
    for key in keys:
        if key["fingerprint"] not in expected:
            continue
        label = f"{check['name']}: key {key['fingerprint']}"
        if key["validity"] == "r":
            problems.append(f"{label} is revoked")
        elif key["expires"] and key["expires"] <= NOW:
            problems.append(f"{label} expired on {key['expires']:%Y-%m-%d}")
        elif key["expires"] and (key["expires"] - NOW).days < WARN_DAYS:
            problems.append(f"{label} expires on {key['expires']:%Y-%m-%d} ({(key['expires'] - NOW).days} days)")
        elif not key["signing"]:
            problems.append(f"{label} has no valid signing key (subkeys expired or revoked)")
        else:
            print(f"OK   {check['name']}: {key['fingerprint']}" + (f", expires {key['expires']:%Y-%m-%d}" if key["expires"] else ", no expiry"))
    return problems, blob


def check_sha256(check, blob, urls):
    problems = []
    live = hashlib.sha256(blob).hexdigest()
    for pin in check.get("sha256Pins", []):
        values, where = pinned(pin)
        for value in values:
            if value.lower() != live:
                problems.append(f"{check['name']}: {', '.join(urls)} now has SHA-256 {live}, {where} pins {value}")
            else:
                print(f"OK   {check['name']}: SHA-256 matches {where}")
    return problems


def run_check(check):
    problems = []
    if "variants" in check:
        pairs, where = pinned(check["variants"], groups=2)
        found_variants = sorted({variant for variant, _ in pairs})
        # Without this a variant the regex stops matching would drop out of the check unnoticed, the others still pass
        if len(found_variants) < check["minVariants"]:
            problems.append(f"{check['name']}: found only {', '.join(found_variants)} in {where}, expected at least {check['minVariants']} variants")
        for variant, value in pairs:
            url = check["urlTemplate"].format(variant=variant)
            found, _ = check_gpg(dict(check, name=f"{check['name']} {variant}"), [value], [url], where)
            problems += found
        return problems
    expected, places = [], []
    for pin in check.get("pins", []):
        values, where = pinned(pin)
        places.append(where)
        for value in values:
            expected.append(fingerprints_of(value))
    if check["kind"] == "gpg":
        # Every place must pin the same set, otherwise the places disagree before any download
        sets = {tuple(sorted(value)) for value in expected}
        if len(sets) > 1:
            return [f"{check['name']}: the pins differ between {', '.join(places)}: {sets}"]
        fingerprints = list(sets.pop())
        urls = [url.format(value=fingerprints[0]) for url in check.get("urls", [])] or [check["urlTemplate"].format(value=fingerprints[0])]
        found, blob = check_gpg(check, fingerprints, urls, ", ".join(places))
        problems += found
        if check.get("sha256Pins"):
            problems += check_sha256(check, blob, urls)
    else:
        blob = b"".join(download(url) for url in check["urls"])
        problems += check_sha256(check, blob, check["urls"])
    return problems


def main():
    if not GITEA_HOST or not GITEA_TOKEN:
        sys.exit("GITEA_HOST and GITEA_TOKEN are required")
    problems = []
    for check in CONFIG["checks"]:
        try:
            problems += run_check(check)
        except Exception as error:
            problems.append(f"{check['name']}: check failed: {error}")
    for problem in problems:
        print(f"FAIL {problem}")
    if os.environ.get("WATCHDOG_REPORT"):
        Path(os.environ["WATCHDOG_REPORT"]).write_text("\n".join(problems) + ("\n" if problems else ""), encoding="utf-8")
    print(f"{len(CONFIG['checks'])} checks, {len(problems)} problem(s)")
    return 1 if problems else 0


RUNNERS = {"check": main}

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in RUNNERS:
        sys.exit(f"usage: {Path(sys.argv[0]).name} {'|'.join(RUNNERS)}")
    sys.exit(RUNNERS[sys.argv[1]]())
