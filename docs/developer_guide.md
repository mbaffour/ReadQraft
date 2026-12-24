# Developer Guide

## Architecture

ReadQraft uses:

- Electron desktop wrapper
- React/Vite frontend
- Python FastAPI local backend
- PyInstaller backend sidecar for packaged builds

The backend binds only to `127.0.0.1`. The frontend never sends arbitrary shell commands. The backend constructs whitelisted subprocess argument arrays for supported tools.

## Local API Authentication

The Electron launcher mints a random per-launch token, passes it to the backend as
`READQRAFT_API_TOKEN` and to the renderer through `additionalArguments`. Every `/api`
route except `/api/health` then requires it, supplied either as the `X-ReadQraft-Token`
header or - for `EventSource` and download links, which cannot set headers - as a
`token` query parameter. When `READQRAFT_API_TOKEN` is unset (plain `npm run backend:dev`)
the API is unauthenticated, as before.

## Backend API

- `GET /api/health`
- `GET /api/tools`
- `POST /api/projects`
- `POST /api/projects/{project_id}/files`
- `GET /api/projects/{project_id}/files` - every file in the project and the samples they form
- `POST /api/projects/{project_id}/run`
- `GET /api/jobs/{job_id}`
- `GET /api/jobs/{job_id}/events`
- `POST /api/jobs/{job_id}/cancel`
- `GET /api/projects/{project_id}/results`
- `GET /api/projects/{project_id}/download`
- `GET /api/projects/{project_id}/reports/{folder}/{filename}` - HTML, shown in place
- `GET /api/projects/{project_id}/files/{folder}/{filename}` - `trimmed`, `reproducibility` or `logs`, as a download

A project with a running job answers 409 to run, upload and delete.

## Data Layout

Projects are stored under `~/.readqraft/projects` by default. Set `READQRAFT_DATA_DIR` to override this in development.

## Mock Mode

`READQRAFT_ALLOW_MOCK_TOOLS=1` allows development without FastQC, fastp, and MultiQC installed.
It is never enabled on a user's behalf: the Electron launcher passes `0` unless the
developer exported `1`. When it is on, the whole run is mocked and every artefact is
marked `MOCK RUN - NOT A REAL ANALYSIS` (results payload, methods text, command log,
session info, MultiQC placeholder, a `MOCK-RUN-DO-NOT-CITE.txt` in the ZIP, and
`*.MOCK.fastq.gz` trimmed files). Without it, a missing required tool fails the run.

## Environment Variables

- `READQRAFT_DATA_DIR` - project storage location.
- `READQRAFT_TOOL_ENV` - directory holding the bundled tool environment.
- `READQRAFT_PYTHON` - interpreter used for `python -m <tool>` fallbacks.
- `READQRAFT_API_TOKEN` - required token for `/api` routes.
- `READQRAFT_ALLOW_MOCK_TOOLS` - developer-only mock mode.
