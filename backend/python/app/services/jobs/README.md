# Scheduled Jobs

Jobs are triggered by **Cloud Scheduler**, which calls an internal endpoint on
the backend (`app/routers/scheduled_job_routes.py`). Each run is a normal HTTP
request, so Cloud Run starts an instance for it and keeps CPU allocated until
the job finishes. An in-process scheduler can't rely on either: the service
scales to zero when idle and throttles CPU between requests.

| Endpoint | Cloud Scheduler frequency (America/Toronto) | Job |
| --- | --- | --- |
| `POST /api/internal/jobs/route-reminders` | `*/30 * * * *` (every 30 min) | Sends the route reminders that came due since the last run |
| `POST /api/internal/jobs/driver-history` | `59 23 * * *` (11:59 PM) | Freezes due routes into driver history |

Reminder times are configured by admins in Settings, so the reminder endpoint
runs every 30 minutes and works out which times are due, recording how far it
has sent in `system_settings.reminders_sent_through`. A retried or duplicate
call therefore never sends the same reminder twice.

## Auth

The endpoints accept only a Google-signed OIDC token from one service account.
Set both in the backend config secret; while either is blank, every call gets
a 503:

- `SCHEDULER_OIDC_AUDIENCE`: the audience Cloud Scheduler requests, e.g. the
  service URL `https://backend-service-<hash>-ue.a.run.app`
- `SCHEDULER_INVOKER_EMAIL`: the service account Cloud Scheduler signs as

## Setting up a Cloud Scheduler job

Cloud Console → Cloud Scheduler → Create job:

- **Target**: HTTP, method `POST`, URL = the **Cloud Run service URL** plus the
  endpoint path. Don't use the Firebase Hosting domain: its proxy times out
  after 60 seconds and retries on its own.
- **Auth header**: "Add OIDC token", service account = `SCHEDULER_INVOKER_EMAIL`,
  audience = `SCHEDULER_OIDC_AUDIENCE`.
- **Timezone**: America/Toronto.

Use **Force run** to trigger a job by hand and check the Cloud Run logs.

## Adding a job

1. Write the job as an `async` function in this directory. Do the whole job
   before returning; don't hand work to a background task, which would be
   frozen once the response is sent.
2. Add a `POST` handler for it in `app/routers/scheduled_job_routes.py`.
3. Create its Cloud Scheduler job as above.

Make jobs safe to run twice. Cloud Scheduler retries a call that fails or
times out.
