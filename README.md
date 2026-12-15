# AI Editorial Team

AI Editorial Team is a learning project that explores how an agentic editorial workflow can be built with Python, LangGraph, OpenAI-backed agents, and production-style infrastructure boundaries.

The project is not intended to be a packaged product, public service, or reusable tool for other teams. It is a personal learning implementation meant to exercise real engineering concerns: orchestration, clean boundaries, external API integration, image generation/rendering, cloud storage, publishing, and tests.

## What It Does

The application runs a command-line editorial workflow:

1. Fetch recent RSS stories from Finance, Artificial Intelligence, and Sports sources.
2. Ask a newsworthiness agent to filter for timely, on-domain stories.
3. Summarize RSS stories when feeds provide missing or placeholder summaries.
4. Rank the three domain candidates with a Chief Editor agent.
5. Generate an X post and Instagram captions.
6. Render local square social-card images.
7. Upload generated images to S3 and create presigned URLs.
8. Attempt to publish an Instagram carousel and an X post.
9. Print the editorial package and publication results in the terminal.

Instagram and X publishers are optional at startup. If their credentials are missing or invalid, the workflow still runs and reports failed publication results for those platforms. OpenAI and S3 configuration are required.

## Project Structure

```text
ai_editorial_team/
  application/        LangGraph workflow orchestration
  domain/             TypedDict models and protocol ports
  infrastructure/     RSS, OpenAI, image, S3, Instagram, and X adapters
  presentation/       CLI output
doc/                  Project documentation and historical milestone notes
scripts/              Local helper scripts
tests/                Unit tests with fakes/mocks around external services
main.py               CLI entrypoint
dashboard.py          Streamlit entrypoint and native page navigation
app_pages/            News landing page and Admin Dashboard page
```

The implementation follows a clean architecture style: the application layer depends on domain ports, while infrastructure adapters handle concrete APIs.

## Requirements

- Python 3.10 or newer
- OpenAI API key
- AWS credentials with access to the configured S3 bucket
- Optional Instagram Graph API credentials
- Optional X API credentials and AWS Secrets Manager token storage

Install dependencies:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Configuration

Create a local `.env` file from the example:

```bash
cp .env.example .env
```

Required for the workflow to start:

```dotenv
OPENAI_API_KEY=
OPENAI_MODEL=gpt-5.5
AWS_REGION=us-east-1
S3_BUCKET_NAME=
```

AWS credentials can come from environment variables, a local AWS profile, or the runtime environment:

```dotenv
AWS_ACCESS_KEY_ID=
AWS_SECRET_ACCESS_KEY=
```

Optional publishing configuration:

```dotenv
META_TOKEN_SOURCE=secrets_manager
INSTAGRAM_PROFESSIONAL_ACCOUNT_ID=
GRAPH_API_VERSION=v24.0

X_CLIENT_ID=
X_CLIENT_SECRET=
```

Instagram reads `META_ACCESS_TOKEN` and `META_TOKEN_REFRESHED_AT` directly from
the existing AWS Secrets Manager JSON secret `ai-editorial-team/prod` on each
workflow execution. Before enabling automatic refresh, store the replacement
**long-lived Instagram Login token** and its actual generation time, for example
`2026-12-14T12:00:00+00:00`. Do not use the deployment time or guess the timestamp.
If its generation time is unknown, generate a replacement token first. Missing,
invalid, future, or non-UTC timestamps stop Instagram publishing with a safe error.

The publisher refreshes tokens at 30 days using the
[Instagram Login refresh endpoint](https://developers.facebook.com/documentation/instagram-platform/instagram-api-with-instagram-login/business-login#refresh-a-long-lived-token).
It validates the returned token and long-lived `expires_in`, persists both token
fields, and immediately uses the refreshed token without changing environment
variables. A temporary refresh failure leaves the secret unchanged and retries
next execution; the old token may still be used before day 59. Near expiry,
publishing is skipped after a failed refresh, since Meta's TTL is slightly less
than 60 days. Expired or revoked tokens require manual reauthorization. A failed
secret update stops Instagram publishing. X is still attempted independently.

X uses the previously working token flow from commit `377df67`: read the current
tokens from Secrets Manager, refresh through X OAuth, re-read the full secret,
merge the returned X token pair, and save with a direct `PutSecretValue`. It does
not use Instagram's version-staging helper or require version-promotion permission.
The application does not retry an ambiguous X secret write with the old result.

Both publishers merge only their own fields, preserving the other platform's
credentials and unrelated settings from the snapshot they read. Instagram retains
its version-checked promotion and retries if an X write wins before that promotion.
**This is not an atomic update across ECS executions.** An Instagram refresh
committed after X reads the secret but before X writes can still be overwritten.
Overlapping X executions can also consume the same refresh token or overwrite a
newer token pair. Avoid overlapping workflow executions, including Run Now versus
scheduled runs; the application currently has no distributed refresh lock. A
successful OAuth rotation followed by a failed secret write can require manual
reauthorization. Restoring code does not repair an already-invalid stored token.

The workflow's ECS **task role** needs `secretsmanager:GetSecretValue` and
`secretsmanager:PutSecretValue` for this secret. Instagram additionally requires
[`secretsmanager:UpdateSecretVersionStage`](https://docs.aws.amazon.com/secretsmanager/latest/apireference/API_UpdateSecretVersionStage.html).
ECS execution-role permission for secret injection alone is insufficient.
Customer-managed KMS encryption additionally requires the existing key's
decrypt/data-key permissions. No infrastructure or IAM policies are changed by
this implementation.

Local development can use the same Secrets Manager flow with a local AWS profile.
For manual local publishing without token storage, set
`META_TOKEN_SOURCE=environment`, `META_ACCESS_TOKEN`, and `META_TOKEN_REFRESHED_AT`
in `.env`. This local mode validates the token's age but does not automatically
refresh or persist it. ECS rejects environment-token mode; production always uses
Secrets Manager. No additional Python dependencies are needed.

See [Operations](doc/Operations.md) for the full environment variable guide, X OAuth bootstrap flow, and common failure modes.

## Running Locally

Run the workflow from the repository root:

```bash
python main.py
```

The command prints ranked stories, generated captions, local image paths, S3 object keys, presigned image URLs, and publication status for Instagram and X.

Launch the Streamlit application locally from your activated virtual environment:

```bash
python -m streamlit run dashboard.py --server.address 127.0.0.1
```

If using the existing `.venv311` environment in this checkout, invoke its Python
directly to avoid picking up an older Streamlit launcher from Anaconda base:

```bash
.venv311/bin/python -m streamlit run dashboard.py --server.address 127.0.0.1
```

Set `DATABASE_URL` in your environment or local `.env` file to read existing
PostgreSQL dashboard data. Use the sidebar to switch between **News** (the
default page at `/`) and **Admin Dashboard** (at `/admin`).

News shows the three ranked stories from the latest run with a successful
Instagram or X publication, plus a date picker for published history. Only
successful publication links are shown; a missing link does not hide a
successfully published story package. Runs with no successful publications are
excluded. News does not initialize AWS clients.

Admin Dashboard retains run status, editorial reasoning, publication statuses,
recent runs, historical posts, and the existing AWS schedule and ECS controls.
AWS credentials are needed only after admin authorization succeeds. Shared story,
publication, and history helpers live in
`ai_editorial_team/presentation/dashboard_shared.py`; the admin renderer lives
in `ai_editorial_team/presentation/dashboard_admin.py`.

News remains public. Admin Dashboard uses Streamlit's native Google sign-in,
configured in the ignored `.streamlit/secrets.toml` file; see
`.streamlit/secrets.example.toml` for the configuration structure. Set your Google
client ID, client secret, and the administrator's email there, and keep the
generated cookie secret private. The shared guard in
`ai_editorial_team/presentation/dashboard_auth.py` requires a logged-in Google
identity, a verified email matching `[admin].email` (case insensitive), and an
unexpired ID token. Missing or invalid configuration or claims deny access.
Authorization runs before loading the admin renderer and again before data
loading, callbacks, and AWS actions. Log out clears administrative task, action,
form, and history state and calls Streamlit's native logout.

For local authentication, open `http://localhost:8501` so the browser's hostname
matches the configured `http://localhost:8501/oauth2callback` redirect. Google
sign-in returns to News; select Admin Dashboard again afterward. When the ID
token expires, log out and sign in again. Google sign-in needs network access,
and the Google consent screen must allow the account (add it as a test user if
the Google application is in testing mode). No extra Google API permissions
are requested. Keep the application local; public deployment is deferred.

Generated local images are written under:

```text
output/images/
```

## Testing

Run the unit test suite:

```bash
python -m unittest discover -s tests
```

The tests use fake or mocked adapters for external services. They cover the workflow, RSS selection, OpenAI client setup, image rendering/storage, Instagram publishing, and X publishing.

## Docker

Build the image:

```bash
docker build -t ai-editorial-team .
```

Run it with environment values supplied by your shell or deployment runtime:

```bash
docker run --env-file .env ai-editorial-team
```

## Documentation

- [Architecture](doc/Architecture.md): current system design and workflow.
- [Operations](doc/Operations.md): environment variables, publishing setup, and runtime notes.
- [Development](doc/Development.md): code organization, extension points, and testing guidance.
- [PRD](doc/PRD.md): historical starting requirements, not the current source of truth.

## Current Limitations

- The Streamlit UI is intended for local use; public deployment is deferred.
- The workflow always expects the three configured domains.
- S3 storage is currently required even when social publishing is unavailable.
- AI image generation is disabled in the workflow; template-rendered images are used by default.
- The project is maintained as a learning exercise, so operational polish is intentionally limited.
