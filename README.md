# Paperless Scan Adapter Helm Package

This repository contains the Python based Paperless Scan Adapter together with an opinionated Helm chart and GitLab CI pipeline that build and publish both the container image and the Helm package to Nexus.

## Repository Layout

- `src/` – Python sources for the adapter.
- `tests/` – Unit tests, run by the CI job `unit-tests`.
- `Dockerfile` – Builds the runtime image used by Kubernetes.
- `helm/` – Helm chart that mirrors the configuration from the original example manifests used during the initial deployment.
- `run/` – Utility scripts invoked by the CI pipeline (and available for local use).

## Configuring the Helm Chart

The chart defaults match the example deployment:

- Configuration values are managed via a ConfigMap (`config.data`) for retry behaviour, target Paperless endpoints and logging.
- `env.secretRefs` wires the Paperless credentials from Kubernetes Secrets, see [Paperless Credentials](#paperless-credentials).
- Persistence is enabled with an SMB backed `PersistentVolume`/`PersistentVolumeClaim`. Toggle creation with `persistence.enabled` or point at an existing claim via `persistence.existingClaim`.
- Additional knobs are exposed for image overrides, image pull secrets, resources, and optional namespace/service creation.

Render values with `helm show values ./helm` and override them through your GitOps repository (e.g. Flux `HelmRelease`).

## Paperless Credentials

| Variable | Default Secret, key | Used |
|---|---|---|
| `PAPERLESS_API_TOKEN` | `paperless-scan-adapter-api-token`, `token` (optional) | always, when it is set |
| `PAPERLESS_ADMIN_PASSWORD` | `paperless-admin`, `password` | only without a token, together with `PAPERLESS_ADMIN_USER` |

- **With a token** the adapter never calls `/api/token/`. The token's user needs only the
  permission to add documents. At startup the token is checked against `/api/statistics/`,
  where a 403 passes, because it proves that the token is valid.
- **Without a token** the adapter logs in once, reuses the token it gets, and logs in again
  only after a 401. When Paperless rejects user and password, the scan moves to the archive
  folder without retries.
- **A rejected static token** is logged as an error of its own (`PAPERLESS_API_TOKEN was
  rejected by Paperless`), without the value. At startup the adapter waits and is not ready.
  Later the scan moves to the archive folder without retries, and is never pruned there: copy
  it back into the scan folder once the token is replaced.
- **A malformed token** (spaces, line breaks or non-ASCII characters inside the value) is a
  configuration error: the adapter logs that, without the value, and exits at startup.
- The variables are read at startup, so restart the pod after creating or changing a Secret.

To run without the admin password, override the list, which Helm replaces as a whole:

```yaml
env:
  secretRefs:
    - name: PAPERLESS_API_TOKEN
      secretName: paperless-scan-adapter-api-token
      secretKey: token
```

## Upload Retries

A failed upload is repeated up to `UPLOAD_RETRY_COUNT` times with exponential backoff
(`UPLOAD_RETRY_BASE_WAIT_SECONDS`), an unreachable Paperless included, and only then moved to
the archive folder. Scans are handled one after the other, so the ones behind it wait.

## Polling and Validation Retries

The scan folder is polled every `SCAN_INTERVAL_SECONDS` (default 15). A file is opened only
once its size and mtime have been unchanged for `MIN_FILE_AGE_SECONDS` (default 15), so a
finished scan is picked up 15 to 30 seconds after its last write.

A PDF without an end-of-file marker is validated again with exponential backoff
(`VALIDATION_RETRY_BASE_WAIT_SECONDS`) and moved to the failed folder after
`VALIDATION_RETRY_COUNT` failed attempts, following one last check. A file that cannot be read (a share error) is logged and
tried again on the next scan; it uses up no attempt. The attempt count and the next retry time are kept in a JSON file at
`RETRY_STATE_PATH` (default `/mnt/scan/.paperless-scan-adapter-state.json`), so a pod restart
continues the count instead of starting over:

- The file lives on the share but outside `SCAN_FOLDER_PATH`. Keep it there when overriding
  the path; its directory has to exist and be writable, because it is replaced atomically
  through a `.tmp` file beside it.
- An entry is dropped when its PDF is gone or when its size or mtime differ from the ones
  that were validated, so a new file under an old name starts from zero.
- A missing or unreadable state file means starting empty, and a failed write is logged as a
  warning. Neither stops the adapter.

## Where a Scan Ends Up

No scan is deleted when it is handled, it moves to one of three folders:

| Outcome | Setting | Default | Pruned |
|---|---|---|---|
| Paperless accepted the upload | `PROCESSED_FOLDER_PATH` | `/mnt/scan/scan/processed` | after `PROCESSED_RETENTION_DAYS` (default 14, at least 1) |
| The upload failed for good | `ARCHIVE_FOLDER_PATH` | `/mnt/scan/scan/archive` | never |
| The file never became a valid PDF | `FAILED_FOLDER_PATH` | `/mnt/scan/scan/failed` | never |

All of them are set in the Helm values under `config.data`.

- **Uploaded scans are kept** because an accepted upload only means that Paperless queued a
  consume task. When Paperless is killed while it processes a scan, the document is lost there.
  To import it again, copy the file from the processed folder back into the scan folder.
- An empty (0 byte) file is the exception: it is taken for a transfer that has not started,
  stays in the scan folder and is not counted.
- The retention period starts with the move, not with the scan. The adapter prunes at startup
  and then every hour, and deletes only PDFs directly in the processed folder.
- Only PDFs directly in `SCAN_FOLDER_PATH` are read, never its subfolders, so the three folders
  may sit inside it. When overriding `SCAN_FOLDER_PATH`, override all three as well.
- When an uploaded scan cannot be moved, it stays in the scan folder and only the move is
  repeated. That is remembered in memory, so a restart in this state uploads it once more.
- The adapter exits at startup when two of the four paths are the same or the retention period
  is below one day.

## Health Endpoint

The adapter serves a small HTTP endpoint (default port `8080`, `HEALTH_PORT`) from a
daemon thread, so it keeps answering even while the worker is busy or blocked.

| Path | Meaning | 200 when | 503 when |
|------|---------|----------|----------|
| `/healthz` | liveness | the worker is not wedged | the loop heartbeat is older than `HEALTH_STALE_AFTER_SECONDS` |
| `/readyz` | readiness | startup finished and the heartbeat is fresh | still waiting for a dependency, or the heartbeat is stale |
| `/metrics` | Prometheus scrape | always | — |

`/metrics` exposes the same state in the Prometheus text format, prefixed
`paperless_scan_adapter_`: `alive`, `ready`, `seconds_since_last_beat`,
`uptime_seconds`, `uploads_total`, `upload_failures_total` and
`validation_failures_total`. The two failure counters show what cannot be seen any other
way: when an upload or a validation fails for good, the adapter moves the file to the
archive or the failed folder and carries on, so the document silently never reaches
Paperless.

A `ClusterIP` Service is enabled by default to give Prometheus a stable target. Nothing
else talks to this workload. It sets `publishNotReadyAddresses`, so Prometheus still reaches
the pod while it is not ready and can read `paperless_scan_adapter_ready 0` instead of
only seeing a failed scrape.

Both return the full state as JSON, which makes them useful to `curl` by hand:

```bash
kubectl -n paperless-ngx port-forward deploy/paperless-scan-adapter 8080:8080
curl -s localhost:8080/healthz | jq
```

**Why liveness is heartbeat based.** The worker polls a network share. If that mount goes
stale, a read can block indefinitely instead of raising, and the process stays `Running`
while no document is ever processed again. The worker therefore records a heartbeat
whenever it reaches a line of code, and every deliberate wait beats in slices
(`HEARTBEAT_SLICE_SECONDS`), so slow work is never mistaken for a wedge. Only a real
block stops the beat. `HEALTH_STALE_AFTER_SECONDS` defaults to 120s, comfortably above
the longest single blocking call (the 60s upload timeout).

**Startup waits instead of exiting.** A missing scan folder or an unreachable Paperless
is not a failure, it is a dependency that has not arrived yet. The adapter retries with
capped exponential backoff and reports `alive` but not `ready` meanwhile. Exiting would
only hand the same wait back to Kubernetes, inflate the restart counter and delay the
start by the CrashLoopBackOff. Missing credentials (neither `PAPERLESS_API_TOKEN` nor
`PAPERLESS_ADMIN_PASSWORD`), a malformed token or an invalid folder
or retention setting still exits immediately, because no amount of retrying fixes a configuration error.

## GitLab CI Pipeline

The pipeline defined in `.gitlab-ci.yml` performs four jobs, the tests first so that a failure publishes nothing:

1. `build-docker-image` – uses `run/build_and_push.sh` to build with Podman and push to `${DOCKER_REGISTRY}/${IMAGE_NAME}:${TAG}`.
2. `build-helm-chart` – packages the chart from `helm/` and pushes it to `${HELM_REPO}` via `run/helm_package.sh` and `run/helm_publish.sh`.
3. `unit-tests` – runs the unit tests in `tests/`.
4. `secret-detection` – scans the repo with Gitleaks.

Provide the following CI variables (usually masked/protected) so the jobs can authenticate against Nexus:

- `DOCKER_REGISTRY`
- `NEXUS_USERNAME`
- `NEXUS_PASSWORD`
- `HELM_LOGIN_URL` (e.g. `registry.pwlab.dev`)
- `HELM_REPO` (e.g. `oci://registry.pwlab.dev/helm`)
- Optional overrides: `IMAGE_NAME`, `TAG`

For local execution export the same variables or create a `.env` file in the repo root (see `.env_template`).

## Useful Commands

```bash
# Run the unit tests (needs src/requirements.txt installed)
python3 -m unittest discover -s tests -v

# Build & push the container image
./run/build_and_push.sh

# Package the chart locally
./run/helm_package.sh

# Publish an already packaged chart
./run/helm_publish.sh

# Render the chart with your overrides
helm template test ./helm -f my-values.yaml
```

The produced Helm chart can then be consumed by your HomeLab GitOps repo once published to Nexus.
