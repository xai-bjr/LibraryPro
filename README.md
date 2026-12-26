# LibraryPro — Library Management System

[![Tests](https://github.com/xai-bjr/LibraryPro/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/xai-bjr/LibraryPro/actions/workflows/tests.yml) · [Project page](https://xai-bjr.github.io/LibraryPro/) · [MIT License](LICENSE)

LibraryPro is a local-first library management application rebuilt as a clean implementation after the earlier application source was lost. The original project was described as a Python desktop application; this reconstruction uses **Flask + SQLite** so staff can use the system from a browser on the library computer or a private local network.

**Deployment note:** the project page is a static showcase. The Flask application is not hosted as a public service by GitHub Pages; run the backend using the instructions below.

> **Reconstruction notice:** this is a new implementation based on the documented project scope. It is not recovered original source code, and it does not claim to reproduce the exact old application's internals.

## Current features

- Staff sign-in with hashed passwords, self-service password changes, an administrator CLI password-reset command, and administrator/librarian roles.
- Dashboard with catalogue, copies, member, loan, overdue, and outstanding-fine summaries.
- Book catalogue: create, search, edit, copy availability, and protected deletion.
- Member records: create, search, edit, activate/deactivate accounts, and view borrowing history with fine balances.
- Circulation: issue an available copy to an active member, set a due date, and record returns.
- Fine handling: calculate overdue fines on return, accept partial or full payments, and preserve a payment ledger with method and receipt reference.
- Renewals and borrowing limits: enforce configurable member loan limits and per-loan renewal limits.
- Audit log: view recent staff actions, circulation changes, settings updates, and recovery events.
- Reports: category breakdown, popular titles, finance summary, and CSV export of circulation history.
- Administration: staff account creation/deactivation and borrowing-rule settings.
- Database backup and restore: create/download consistent SQLite backups, validate integrity before restore, and automatically create a pre-restore recovery copy.
- Security controls: CSRF protection, hashed passwords, administrator/librarian permissions, 5-failure login throttling, permanent eight-hour sessions, secure production-cookie enforcement, parameterised SQL, foreign-key constraints, security headers, request-size limits, and automated tests.
- Concurrency controls: write-locked issue/return/renewal/payment operations, conditional inventory updates, and a configurable SQLite busy timeout.
- CSV export protects spreadsheet users against formula-injection cells.

## Requirements

- Python 3.10 or newer
- pip
- A modern browser (no frontend build tools or Node.js required)

## Windows 10 / 11 setup

Open PowerShell in the repository folder:

~~~powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
~~~

Create a strong application secret for the current PowerShell session:

~~~powershell
$env:LIBRARYPRO_SECRET_KEY = (py -c "import secrets; print(secrets.token_hex(32))")
~~~

Create the first administrator. The command asks for a password and confirmation. Use at least 12 characters:

~~~powershell
python -m flask --app app create-admin
# Later, reset an account from the trusted server shell:
python -m flask --app app reset-password
~~~

Start the application:

~~~powershell
python app.py
~~~

Open **http://127.0.0.1:5000** and sign in with the administrator username and password you just created.

## Linux / macOS setup

~~~bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
export LIBRARYPRO_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
python -m flask --app app create-admin
python app.py
~~~

Then open **http://127.0.0.1:5000**.

## Database and backups

By default, the SQLite database is stored at instance/librarypro.sqlite3. Backup files are written to instance/backups/. Both locations are excluded from Git by .gitignore.

You can change these locations with the LIBRARYPRO_DATABASE and LIBRARYPRO_BACKUP_DIR environment variables.

Create backups from **Settings & backups** while signed in as an administrator. Downloaded database files contain member and circulation data. Restrict access to them, keep an off-device copy, and never commit them to Git.

## Staff roles

| Capability | Administrator | Librarian |
|---|:---:|:---:|
| View dashboard and reports | Yes | Yes |
| Manage books and members | Yes | Yes |
| Issue and return books | Yes | Yes |
| Review and settle fines | Yes | Yes |
| Create/deactivate staff accounts | Yes | No |
| Change borrowing rules | Yes | No |
| Create/download database backups | Yes | No |

## Run automated tests

~~~bash
python -m unittest discover -s tests -v
~~~

The 16 test methods cover sign-in and throttling, session persistence, dashboard and security headers, CSRF validation, borrowing limits, concurrent issue attempts, renewals, circulation, partial fine payments, password changes, role restrictions, CSV formula-injection protection, backup restore, corrupt-backup rejection, audit events, inactive-member checks, member history, and legacy-database migration.

## Production deployment

The repository includes a non-root Docker image and Compose configuration. Production mode refuses to start without a persistent secret of at least 32 characters and secure cookies.

1. Put a 32-byte-or-longer random secret in the deployment environment as LIBRARYPRO_SECRET_KEY.
2. Place the application behind an HTTPS reverse proxy. Do not expose the container's HTTP port directly to the internet.
3. Start it with Docker Compose. The database and backup directory live in a persistent named volume.
4. Create the first administrator inside the running container using the CLI command below.
5. Back up the persistent volume separately and periodically test a restore.

~~~bash
export LIBRARYPRO_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
docker compose up --build -d
docker compose exec librarypro flask --app app create-admin
~~~

The Compose port binds to 127.0.0.1:8000 for a local HTTPS reverse proxy to reach. The repository contains deployment configuration but does **not** deploy or host a public instance by itself. Configure DNS, TLS, firewall policy, monitoring, and off-host backups in your hosting environment.

For a Windows server without Docker, install dependencies and run Waitress behind a trusted HTTPS reverse proxy:

~~~powershell
$env:LIBRARYPRO_SECRET_KEY = (py -c "import secrets; print(secrets.token_hex(32))")
$env:LIBRARYPRO_ENV = "production"
$env:LIBRARYPRO_COOKIE_SECURE = "1"
waitress-serve --host=127.0.0.1 --port=5000 wsgi:app
~~~

On Linux, Gunicorn can serve WSGI behind an HTTPS reverse proxy:

~~~bash
export LIBRARYPRO_ENV=production
export LIBRARYPRO_COOKIE_SECURE=1
gunicorn --workers 2 --threads 4 --bind 127.0.0.1:8000 wsgi:app
~~~

## Private-network development use

By default the development server listens only on 127.0.0.1. For a small, trusted LAN test only, you can run:

~~~bash
python -m flask --app app run --host 0.0.0.0 --port 5000
~~~

Then open http://<library-computer-ip>:5000 from another device on the same private network. Allow the port only on the private network profile. Do **not** expose Flask's development server directly to the public internet. For production, use a production WSGI server behind HTTPS, set a persistent high-entropy LIBRARYPRO_SECRET_KEY, secure the host, and configure secure cookies.

## Project structure

~~~text
LibraryPro/
├── app.py
├── wsgi.py
├── librarypro/
│   ├── __init__.py
│   ├── auth.py
│   ├── db.py
│   ├── views.py
│   ├── static/
│   │   ├── app.css
│   │   └── app.js
│   └── templates/
│       ├── password_change.html
│       └── fine_payment.html
├── Dockerfile
├── compose.yaml
├── tests/
│   └── test_app.py
├── instance/             # created locally; ignored by Git
└── requirements.txt
~~~

## Important operational notes

- No default administrator password is shipped. Create the initial administrator through the CLI.
- The application currently supports one local SQLite database file. It is intended for a small library or a controlled pilot, not as a multi-tenant hosted SaaS platform.
- SQLite is suitable for a small library deployment. For a larger multi-branch organisation or high write concurrency, migrate to PostgreSQL before scaling out.
- Existing historical fine balances are carried forward. Payments made before the payment-ledger feature do not have retroactive transaction rows.
- Backups should be copied to a separate trusted device or storage location and periodically tested by restoring them to a separate instance.
- Use real member data only after reviewing your local privacy, retention, and access-control requirements.

## Project

Maintained by [TechValorPK](https://github.com/xai-bjr).
