# vgs-stars

STARS Authorisation Expiry Notification Service - A FastAPI backend to notify users of upcoming expirations in their STARS engineering authorisations.

## Overview

This service provides a REST API that checks for expiring STARS authorisations and amber currencies and sends email notifications. It's designed to scale to zero when idle and be triggered by external schedulers (e.g., Google Cloud Scheduler, cron).

## Development Setup

1. Install Poetry and project dependencies:

   ```bash
   python -m pip install poetry
   python -m poetry install
   ```

2. Install pre-commit hooks:

   ```bash
   poetry run pre-commit install
   ```

3. Configure your environment variables by creating a `.env` file in the project root. Refer to `.env.example` for the required variables.

    ```bash
    cp .env.example .env
    ```

   Edit `.env` and add your credentials:
   - STARS API credentials (URI and API key)
   - Resend API key and verified sending domain
   - Organisation unit ID and resource ID defaults
   - Google Cloud configuration for Firestore

## Running the Application

### Development Server

Start the FastAPI development server with hot reload:

```bash
poetry run python run.py
```

The API will be available at `http://localhost:8000`

### API Documentation

Once running, visit `http://localhost:8000/docs` for interactive Swagger documentation.

## API Endpoints

### Health

- `GET /health` - Basic liveness check (returns status and timestamp)
- `GET /health/ready` - Readiness check (verifies Firestore and STARS API connectivity)

### Authorisations

- `POST /auths/notify-auth-expiry` - Check for expiring auths and send email notifications
  - Optional body: `{"unit_id": "string", "warning_days": int}`
  - Returns counts of sent/failed notifications and summary
- `POST /auths/notify-auth-expiry/user` - Send expiry notification for a single user
  - Body: `{"resource_id": "R:XXXXX", "unit_id": "string", "warning_days": int}`
  - Returns counts of sent/failed notifications and summary
  - Does not deduplicate or persist notifications; intended for ad-hoc sends
- `GET /auths/expiring` - List expiring auths without sending notifications (for debugging)
  - Query params: `unit_id` (optional), `warning_days` (optional)
  - Returns list of expiring authorisations
- `POST /auths/test-email` - Send a test notification email (for debugging)
  - Body: `{"email": "test@example.com", "resource_id": "string"}`

## Roster

Who is available to fly on which weekend, replacing the availability
spreadsheet. The spec, including every endpoint, is the
[Roster Dashboard Plan](https://claude.ai/artifact/PxKjZRia9zLnGtDWJBoytp)
page. Where the code disagrees with it, the page wins.

### First-time setup

The roster shows nobody until the squadron is copied over from STARS. The
`roster-sync-people` job below does this nightly; to run it now:

```bash
gcloud scheduler jobs run roster-sync-people --project=vgs-stars-dev --location=europe-west2
```

It copies everyone in your unit with their rank, initials, instructor
category, service number and STARS home unit, and marks anyone who has left
as inactive. It does the same for every squadron registered in `units`; the
roster still shows only your unit. If one squadron fails, the others still
sync, and the response lists it under `failedUnits`.

Next, choose who can run the roster. In the Firestore console, open the
`roster_people` collection and set `role` to `admin` on each of them. Admins
are the only ones who can create a month, change its dates, or set someone
else's availability. The sync never changes `role`.

## Testing

```bash
poetry run pytest
```

The roster sign-in tests run against the Firestore emulator and **skip** without:

```bash
gcloud components install cloud-firestore-emulator   # once
gcloud emulators firestore start --host-port=localhost:8080 &
FIRESTORE_EMULATOR_HOST=localhost:8080 poetry run pytest
```

### End-to-end

`tests/test_e2e.py` hits a **deployed** service and **skips** without its env
vars. It runs after every deploy, and by hand with:

```bash
export E2E_BASE_URL="$(gcloud run services describe vgs-stars-api \
  --project vgs-stars-dev --region europe-west2 --format 'value(status.url)')"
export E2E_ROSTER_KEY=...          # a key scoped roster:read
export STARS_ORG_UNIT_ID=...       # same value as the deployed service
export GOOGLE_CLOUD_PROJECT=vgs-stars-dev
poetry run pytest tests/test_e2e.py -v
```

## Usage Example

Trigger a notification check:

```bash
curl -X POST http://localhost:8000/auths/notify-auth-expiry \
  -H "Content-Type: application/json" \
  -d '{"unit_id": "206749", "warning_days": 30}'
```

Trigger a single-user notification check:

```bash
curl -X POST http://localhost:8000/auths/notify-auth-expiry/user \
  -H "Content-Type: application/json" \
  -d '{"resource_id": "R:XXXXX", "warning_days": 30}'
```

## Deployment

Merging to `main` deploys to Cloud Run via `.github/workflows/deploy.yml`; runtime config lives in `deploy/env-dev.yaml`.

## External Scheduling

The API is designed to be triggered externally. Example schedulers:

- **Google Cloud Scheduler** - HTTP POST to `/auths/notify-auth-expiry` daily
- **Azure Logic Apps** - Recurrence trigger calling the API
- **AWS EventBridge + Lambda** - Scheduled Lambda invokes the API
- **Cron job** - `curl` command in crontab

The roster jobs are set up once with:

```bash
SERVICE_URL=https://vgs-stars-api-746685680538.europe-west2.run.app
for job in "roster-sync-people 0 6 sync-people" "roster-reminders 0 9 reminders"; do
  set -- $job
  gcloud scheduler jobs create http "$1" --project=vgs-stars-dev --location=europe-west2 \
    --schedule="$2 $3 * * *" --time-zone=Europe/London --http-method=POST \
    --uri="$SERVICE_URL/roster/tasks/$4" --oidc-token-audience="$SERVICE_URL" \
    --oidc-service-account-email=vgs-stars-api@vgs-stars-dev.iam.gserviceaccount.com \
    --attempt-deadline=300s --max-retry-attempts=3 --min-backoff=5m
done
```

15 minutes after a month or course opens, and every `ROSTER_REMINDER_EVERY_DAYS` (3) days after the newest opening, anyone with blank dates gets one email; on freeze day the admins get the list.

When users ask to change frozen dates, the admins get one email listing them once no new request has come in for 15 minutes.

When an admin changes a user's answer, or approves or rejects their request, that user gets one email listing them once no admin has changed or decided anything of theirs for 15 minutes. A rejection includes the admin's reason.

## Alerting

An email is sent to the owner whenever `vgs-stars-api` logs an error or a scheduled job fails. Set up once with:

```bash
gcloud alpha monitoring channels create --project=vgs-stars-dev \
  --display-name="STARS owner" --type=email \
  --channel-labels=email_address=mjennings061@gmail.com

gcloud alpha monitoring policies create --project=vgs-stars-dev --policy='
displayName: vgs-stars-api errors
combiner: OR
conditions:
- displayName: ERROR log entry
  conditionMatchedLog:
    filter: |
      (resource.type="cloud_scheduler_job" OR (resource.type="cloud_run_revision"
      AND resource.labels.service_name="vgs-stars-api")) AND severity>=ERROR
alertStrategy:
  notificationRateLimit:
    period: 300s
  autoClose: 1800s
notificationChannels:
- CHANNEL_NAME_FROM_PREVIOUS_COMMAND
'
```

## History retention

Roster edit logs, and change logs once decided, are deleted 730 days later. Set up once:

```bash
gcloud firestore fields ttls update expireAt --collection-group=roster_changes --enable-ttl --project=vgs-stars-dev
gcloud firestore fields ttls update expireAt --collection-group=roster_day_edits --enable-ttl --project=vgs-stars-dev
gcloud firestore indexes fields update expireAt --collection-group=roster_changes --disable-indexes --project=vgs-stars-dev
gcloud firestore indexes fields update expireAt --collection-group=roster_day_edits --disable-indexes --project=vgs-stars-dev
```

## Backups

Daily, kept 4 weeks in europe-west2. Set up once:

```bash
gcloud firestore backups schedules create --project=vgs-stars-dev --database='(default)' --recurrence=daily --retention=4w
gcloud firestore databases update --project=vgs-stars-dev --database='(default)' --delete-protection
```

To restore, take an ID from:

```bash
gcloud firestore backups list --project=vgs-stars-dev --location=europe-west2
```

Then restore with:

```bash
gcloud firestore databases restore --source-backup=projects/vgs-stars-dev/locations/europe-west2/backups/ID --destination-database=restore-test
```

## Managing Users

Scheduled jobs and queued tasks sign in with a Google token from `vgs-stars-api@vgs-stars-dev.iam.gserviceaccount.com`. Every other endpoint except `/health` requires an API key stored in Firestore. Keys live in the `users` collection with fields `name` and `api_key` (hashed). To create one:

1) Ensure your `.env` has Google Cloud settings configured, then install deps: `poetry install`.
2) Run the helper and follow the prompt:

   ```bash
   poetry run python scripts/users.py --name "661VGS"
   ```

3) Copy the printed API key once; the database stores only the SHA-256 hash in `api_key`.
4) Call the API with the header shown (defaults to `X-API-Key`):

   ```bash
   curl -H "X-API-Key: <your key>" http://localhost:8000/auths/expiring
   ```

To revoke, remove the user document from `users` or replace the stored hash.

## Registering a Squadron

Squadrons that use a module such as the winch are documents in the `units` collection, keyed by their STARS org unit id, with `name` and `modules`. The roster does not use these; it keeps `STARS_ORG_UNIT_ID`. Every STARS call uses `STARS_API_KEY`, which must be able to read every registered unit. To register a squadron for the winch:

```bash
poetry run python scripts/units.py --unit-id <STARS org unit id> --name "661 VGS"
```
