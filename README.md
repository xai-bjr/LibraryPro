# LibraryPro — Library Management System

LibraryPro is a local-first library management application rebuilt as a clean implementation after the earlier application source was lost. The original project was described as a Python desktop application; this reconstruction uses **Flask + SQLite** so staff can use the system from a browser on the library computer or a private local network.

> **Reconstruction notice:** this is a new implementation based on the documented project scope. It is not recovered original source code, and it does not claim to reproduce the exact old application's internals.

## Current features

- Staff sign-in with hashed passwords and administrator/librarian roles.
- Dashboard with catalogue, copies, member, loan, overdue, and outstanding-fine summaries.
- Book catalogue: create, search, edit, copy availability, and protected deletion.
- Member records: create, search, edit, and activate/deactivate accounts.
- Circulation: issue an available copy to an active member, set a due date, and record returns.
- Fine handling: calculate overdue fines on return using the configured daily rate and record full settlement.
- Reports: category breakdown, popular titles, finance summary, and CSV export of circulation history.
- Administration: staff account creation/deactivation and borrowing-rule settings.
- Database backup: create a consistent SQLite backup and download it from the admin screen.
- CSRF protection, password hashing, role checks, parameterised SQL, foreign-key constraints, security headers, and automated tests.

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

The test suite covers sign-in, dashboard access, CSRF validation, circulation and fine calculations, role restrictions, CSV export, and database backup creation.

## Private-network use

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
├── tests/
│   └── test_app.py
├── instance/             # created locally; ignored by Git
└── requirements.txt
~~~

## Important operational notes

- No default administrator password is shipped. Create the initial administrator through the CLI.
- The application currently supports one local SQLite database file. It is intended for a small library or a controlled pilot, not as a multi-tenant hosted SaaS platform.
- Backups should be copied to a separate trusted device or storage location and periodically tested by restoring them to a separate instance.
- Use real member data only after reviewing your local privacy, retention, and access-control requirements.

## Project

Maintained by [TechValorPK](https://github.com/xai-bjr).
