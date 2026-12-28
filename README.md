# GitHub Actions for ONLYOFFICE

Repository contains reusable workflow actions and configuration files used across ONLYOFFICE repositories.

## Reusable actions usage

Workflows are called from other ONLYOFFICE repositories. Example:

```yaml
name: lint

on:
  pull_request:
    types: [opened, reopened, synchronize]
    paths-ignore:
      - '.github/**'
      - '**/README.md'
      - '**/CHANGELOG.md'
      - '**/LICENSE'

jobs:
  lint-chart:
    name: lint chart ${{ github.event.repository.name }}
    uses: ONLYOFFICE/ga-common/.github/workflows/helm-units.yaml@master
    with:
      ct_version: 3.8.0
      enable_yaml_lint: true
      enable_kube_lint: true
```

---

## Workflows

### Helm charts linter

Checks Helm charts for YAML formatting compliance and Kubernetes manifest rules.

### k8s Deprecated resources validator

Checks Kubernetes YAML manifests for deprecated API versions and resources.

### Snyk scanner

Weekly scan of the organization's open repositories for incorrectly formatted GitHub Actions.

### Workflows notification

Scheduled job that monitors workflow and buildserver failures across multiple repositories and sends Telegram notifications.

### Workflows keepalive

Monthly empty commit to `feature/keeplive` to keep the repository active and prevent GitHub from disabling scheduled workflows.

### Document Server / Desktop CI (install & test)

Manually dispatched job that installs a given Document Server / Desktop Editors build across Windows and macOS runners for each edition and package type (inno-setup, MSI/advanced-installer, portable, DMG). The Windows Document Server job additionally waits for a healthcheck and runs the Puppeteer smoke-test suite; the Desktop Windows/macOS jobs verify the install/mount and report the installed version.

### Update copyright year

Runs on the Monday between December 20 and 26 at 07:00 UTC to open copyright update PRs for the next year, then sends one Telegram summary with the created PRs and any repository failures. Repositories are configured in `.gitea/workflows/update-year.yml`, which also supports manual dry runs.

### Renovate

Keeps the GitHub Actions pinned by commit SHA in the workflows of connected Gitea repositories up to date, as well as the images pinned by tag and digest (`name:tag@sha256:...`), the downloads pinned by version and SHA-256 (the post-upgrade script `renovate/pin-checksums.mjs` swaps the checksums) and the npm helpers of document-server-package. Runs every Monday at 03:00 UTC (`.gitea/workflows/renovate.yml`) and opens one pull request per repository and group (`workflow actions`, `pinned images`, `pinned downloads`, `npm helpers`) with all its bumps (major updates included), asking the `reviewers` of `renovate-preset.json` for a review. The rules of all repositories live in `renovate-preset.json` here and are forced on every run, so the repositories need no `renovate.json` and one left in a repository changes nothing. The pull requests go to the newest `release/*` or `hotfix/*` branch, or to `develop` when there is none, or to the default branch when there is no `develop` either. Being listed is what makes a repository take part (nothing is onboarded automatically). The list of repositories comes from the `repositories` input or the `RENOVATE_REPOSITORIES` variable, by default ga-common, DocSpace-buildtools, DocSpace, Docker-DocumentServer, OneClickInstall-Docs, OneClickInstall-Workspace and document-server-package. A manual run is a dry run unless `dry_run` is set to `false`, and it ignores the repositories' schedule; it also takes `renovate_version` and `log_level` (`debug` for the full lookup details). Every real run that opens or closes pull requests sends one Telegram message with the links, grouped by repository; a failed run sends a Telegram alert.

Needs the `CI_GITEA_HOST`, `PAT_GITEA_TOKEN` (write access to the listed repositories), `RENOVATE_GITHUB_COM_TOKEN` (a public read-only GitHub token, Renovate looks the versions up on github.com) and `TELEGRAM_*` secrets.

### Pin Watchdog

Checks every Monday at 04:00 UTC (`.gitea/workflows/pin-watchdog.yml`) the signing keys the connected repositories pin by fingerprint and the downloads behind a moving link pinned by SHA-256, which Renovate cannot update: a changed or added key, a revoked key, one expiring within 60 days, or a changed file is sent to Telegram. The expected values are read from the pinning files themselves (`.gitea/pin-watchdog.json` names the file and a regex for each); a manual run is available.

Needs the `CI_GITEA_HOST`, `PAT_GITEA_TOKEN` (read access to the pinning repositories) and `TELEGRAM_*` secrets.

### Claude Code Review

Automated AI code review for pull requests across all connected Gitea repositories.

An AWS Lambda webhook (`review/lambda/`) receives PR events, verifies the signature, and dispatches `.gitea/workflows/claude-review.yml`. The workflow runs Claude Code against the PR diff and posts a structured review comment with a `✅ APPROVE` / `❌ BLOCKED` verdict and commit status. On subsequent pushes the same comment is updated in place.

- `.gitea/workflows/claude-review.yml` — workflow definition
- `review/REVIEW.md` — review prompt template
- `.gitea/scripts/review-run.sh` — the workflow's shell steps (Gitea API helpers, prepare/post, sandbox)
- `.gitea/scripts/common.py bugzilla-context` — extracts referenced bug IDs, fetches each via the REST API, renders them for the prompt
- `review/lambda/` — Lambda webhook dispatcher

### Jenkins Build-Failure Review

Automated AI root-cause analysis for failed Jenkins builds of the ONLYOFFICE editors.

The analysis runs on demand. Jenkins posts the build-result message to Telegram with a "🤖 Ask Claude" button; the bot in `jenkins_review_bot/` catches the press, checks the chat and user against its allowlists and dispatches `.github/workflows/jenkins-analyze-build.yaml` with the branch, build number and message id (it can also be started manually with `gh workflow run`). The workflow pulls only the failed stages' logs from the Jenkins API, resolves the exact as-built commit of every repo, lets Claude pick which repos it needs and clones them at those commits, then runs Claude Code against each failed stage to find the root cause. It reports a per-stage diagnosis (cause + fix) to Telegram as Markdown files plus a full report archive.

#### Flow

1. **Fetch failed stages** — `wfapi` lists the pipeline stages; only `FAILED` ones are pulled, decoded (HTML/ANSI stripped) and saved as `stage_<id>_<slug>.log`.
2. **Resolve checkout** — the build's `BuildData` (Git plugin) gives `repo -> commit` for all repos, straight from the Jenkins API (no console log parsing).
3. **Select repos (phase 1)** — Claude reads the stage logs + the repo list and returns the smallest set of repos needed to investigate (base repos always added).
4. **Clone** — the selected repos are cloned at their exact as-built commits under `src/`.
5. **Root-cause (phase 2)** — Claude Code analyzes each failed stage over `src/`, guided by a build map, and emits a schema-validated JSON diagnosis.
6. **Report** — each diagnosis is rendered to `stage_<slug>.md` and sent to Telegram, with a full `stages_report_<build>.zip`.

#### Egress containment

Phases 1–2 run `claude -p` over **untrusted** input — Jenkins build logs (arbitrary tool/compiler output) and cloned proprietary source — with the `Bash` tool and the Anthropic key in the job env. A prompt injection could otherwise try to exfiltrate the key or the source. Rather than rely on "treat as data" prompt wording alone, the workflow splits into two jobs by trust domain, each pinning a `step-security/harden-runner` egress allowlist (`egress-policy: block`) as its first step so there is nowhere to exfiltrate to even if the model is hijacked:

- **`analyze`** runs Claude. Its allowlist covers only what phases 1–5 legitimately fetch (Anthropic, Jenkins, Gitea, npm, GitHub). It deliberately does **not** include `api.telegram.org`: the Telegram Bot API is an open, token-agnostic write endpoint (an attacker would use their own bot, not ours), so leaving it reachable from the Claude job would re-open the exfiltration channel. `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` keeps the CLI itself to `api.anthropic.com`.
- **`report`** (`needs: analyze`, `if: always()`) posts the finished analysis to Telegram. It never runs Claude, never clones source, and has no untrusted Bash — it only downloads the analysis artifacts and `curl`s them to the fixed org chat. It is the only job allowed to reach `api.telegram.org`.

When adding a step that calls a new host, add it to that job's `allowed-endpoints` (an `egress-policy: audit` run lists what gets blocked). This is the GitHub-Actions-native counterpart of the Docker/Squid sandbox the Gitea PR-review pipeline uses for the same reason.

#### Files

- `.github/workflows/jenkins-analyze-build.yaml` — workflow definition (dispatched by the Telegram button bot or manually)
- `jenkins_review_bot/` — Telegram bot behind the "🤖 Ask Claude" button; setup and `.env` in its own README
- `jenkins_review_tools/fetch_failed_stages.sh` — pulls & cleans the logs of the FAILED pipeline stages via `wfapi`
- `jenkins_review_tools/jenkins_checkout.py` — builds `checkout.json` (repo → commit → branch) from the Jenkins `BuildData` API
- `jenkins_review_tools/select-repos.tmpl` — phase-1 prompt: which repos to clone
- `jenkins_review_tools/select_repos.py` — validates Claude's picks against the checkout and adds base repos
- `jenkins_review_tools/build-prompt.tmpl` — phase-2 prompt: the root-cause task template
- `jenkins_review_tools/build-overview.md` — static map of how ONLYOFFICE builds (orientation for Claude)
- `jenkins_review_tools/diag-schema.json` — JSON schema that the diagnosis must match (`--json-schema`)
- `jenkins_review_tools/extract_diag.py` — extracts the diagnosis object from the `claude -p` output
- `jenkins_review_tools/render_md.py` — renders a diagnosis into a readable `stage_<slug>.md`

#### Configuration

- **vars:** `JENKINS_URL`, `GITEA_URL`
- **secrets:** `JENKINS_USER`, `JENKINS_TOKEN`, `GITEA_TOKEN`, `JENKINS_ANTHROPIC_API_KEY`, `BUILD_NOTIFY_TELEGRAM_BOT_TOKEN`, `BUILD_NOTIFY_TELEGRAM_CHAT_ID`, `ARTIFACT_PASSPHRASE` (e.g. `openssl rand -base64 32`)
