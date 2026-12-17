# CareFlow Hospital Platform

Server-rendered Django hospital management application for patient registration, doctors, appointments, queues, consultations, prescriptions, billing, pharmacy, laboratory, insurance, IPD, AI insights, operations, performance and security.

## Run locally

```powershell
py -3.13 -m pip install -r requirements.txt
# Configure DATABASE_URL in the root .env file before running migrations.
py -3.13 manage.py migrate
py -3.13 manage.py runserver
```

Open `http://127.0.0.1:8000/`.

Copy `.env.example` to `.env` and configure secrets in the process environment before production use.

## PostgreSQL database

The application requires PostgreSQL through `DATABASE_URL`; it no longer falls back to SQLite. For local development, set `DATABASE_URL` in the root `.env` to your local PostgreSQL connection URL. On Render, create or select a PostgreSQL database and set the web service's `DATABASE_URL` to that database's internal connection URL. Never commit the connection URL or share it in chat.

Existing records in a local `db.sqlite3` are not copied automatically. The file is retained locally and ignored by Git; migrate existing records separately before relying on the PostgreSQL database.

For Render, use this build command:

```text
pip install -r requirements.txt && python manage.py collectstatic --no-input
```

Use this start command:

```text
python manage.py migrate --noinput && gunicorn careflow.wsgi:application --bind 0.0.0.0:$PORT
```

After deploying, run this once from the Render Shell to add sample departments to the connected database:

```text
python manage.py seed_demo_departments
```

The command is safe to rerun and does not create doctors or patient records. Add real clinic staff and schedules through Django admin.

## Appointments and WhatsApp

Reception can configure repeating doctor hours under **Doctor schedules**. The WhatsApp booking flow asks for a department, doctor, date, and time, offers configured free slots, and checks for booking conflicts before creating the appointment. If no weekly hours are configured for that doctor, it accepts a preferred time and still checks for conflicts. New patients are asked for the minimum demographics required by the clinic record.

The reception dashboard shows today's appointments and upcoming follow-ups. Staff can review and reply to patient enquiries in **WhatsApp inbox**. Patients can opt in to reminder messages after a WhatsApp booking; reception can record consent during manual booking. `STOP` revokes reminder consent and cancels pending reminders.

The WhatsApp Cloud API needs valid Meta credentials, a publicly reachable HTTPS deployment, and approved message templates. Add these values to `.env`:

```text
WHATSAPP_PHONE_NUMBER_ID=
WHATSAPP_ACCESS_TOKEN=
WHATSAPP_APP_SECRET=
WHATSAPP_VERIFY_TOKEN=
WHATSAPP_GRAPH_VERSION=v21.0
WHATSAPP_TEMPLATE_LANGUAGE=en
```

Configure Meta's webhook callback URL as `https://your-domain/webhooks/whatsapp/`, with the same verify token and app secret. Subscribe to the `messages` webhook field. Incoming webhook signatures are required and verified.

Template names can be overridden with the `WHATSAPP_TEMPLATE_*` variables in `.env.example`. The approved template body placeholders must follow these parameter orders:

- Appointment confirmation: patient, doctor, department, date, time, token.
- 24-hour and 3-hour reminders: patient, doctor, date, time.
- Follow-up reminder: patient, follow-up date, doctor.
- Feedback request: patient, doctor.

The durable outbox sends confirmations, chat replies, reminders, follow-up reminders, and feedback requests. Run the worker continuously so chat replies and due messages are dispatched, and reminders are queued ahead of appointment times:

```powershell
py -3.13 manage.py run_whatsapp_automation --loop --interval 10
```

Run that command as a supervised service or Windows Scheduled Task in production. The default 10-second polling interval keeps replies and confirmations near-immediate; without the worker, messages remain in the outbox. Without Meta credentials and approved templates, the Meta API cannot deliver messages. The reminder scheduler uses the configured `TIME_ZONE` (default `Asia/Kolkata`).

## Verification

```powershell
py -3.13 manage.py check
py -3.13 manage.py makemigrations --check --dry-run
py -3.13 manage.py test core.tests -v 1
```

## Demo login

Create a staff account:

```powershell
py -3.13 manage.py createsuperuser
```
