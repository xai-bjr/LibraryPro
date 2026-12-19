import os
import secrets
from datetime import datetime, timedelta
from functools import wraps

import click
from flask import Flask, abort, g, redirect, request, session, url_for
from werkzeug.security import generate_password_hash

from .db import close_db, get_db, init_db, log_action
from .views import bp


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("LIBRARYPRO_SECRET_KEY") or secrets.token_hex(32),
        SESSION_COOKIE_NAME="librarypro_session",
        SESSION_REFRESH_EACH_REQUEST=True,
        MAX_CONTENT_LENGTH=8 * 1024 * 1024,
        DATABASE=os.environ.get(
            "LIBRARYPRO_DATABASE",
            os.path.join(app.instance_path, "librarypro.sqlite3"),
        ),
        BACKUP_DIR=os.environ.get(
            "LIBRARYPRO_BACKUP_DIR",
            os.path.join(app.instance_path, "backups"),
        ),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=(
            os.environ.get("LIBRARYPRO_COOKIE_SECURE", "1" if os.environ.get("LIBRARYPRO_ENV") == "production" else "0") == "1"
        ),
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        SESSION_PERMANENT=True,
        LOGIN_RATE_LIMIT=5,
        LOGIN_RATE_WINDOW=900,
        LOGIN_RATE_LOCK=900,
        WTF_CSRF_ENABLED=True,
    )
    if test_config:
        app.config.update(test_config)

    if os.environ.get("LIBRARYPRO_ENV", "development").lower() == "production":
        configured_secret = os.environ.get("LIBRARYPRO_SECRET_KEY", "")
        if len(configured_secret) < 32:
            raise RuntimeError("Production requires LIBRARYPRO_SECRET_KEY with at least 32 characters.")
        if not app.config["SESSION_COOKIE_SECURE"]:
            raise RuntimeError("Production sessions must use secure cookies over HTTPS.")

    os.makedirs(app.instance_path, exist_ok=True)
    os.makedirs(app.config["BACKUP_DIR"], exist_ok=True)
    if app.config["DATABASE"] != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(app.config["DATABASE"])), exist_ok=True)

    @app.before_request
    def load_user_and_check_csrf():
        user_id = session.get("user_id")
        g.user = None
        if user_id:
            g.user = get_db().execute(
                "SELECT id, username, role, active FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if not g.user or not g.user["active"]:
                session.clear()
                g.user = None

        if (
            app.config["WTF_CSRF_ENABLED"]
            and request.method in {"POST", "PUT", "PATCH", "DELETE"}
        ):
            expected = session.get("csrf_token", "")
            supplied = request.form.get("csrf_token", "")
            if not expected or not secrets.compare_digest(expected, supplied):
                abort(400, description="Your form session expired. Refresh the page and try again.")

    @app.context_processor
    def inject_template_helpers():
        def csrf_token():
            if "csrf_token" not in session:
                session["csrf_token"] = secrets.token_urlsafe(32)
            return session["csrf_token"]

        current = datetime.now()
        return {"csrf_token": csrf_token, "now_date": current.date().isoformat(), "now_hour": current.hour}

    @app.after_request
    def add_security_headers(response):
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if app.config["SESSION_COOKIE_SECURE"]:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self'; script-src 'self'; "
            "img-src 'self' data:; base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
        )
        return response

    app.teardown_appcontext(close_db)
    app.register_blueprint(bp)

    with app.app_context():
        init_db()

    @app.cli.command("init-db")
    def init_db_command():
        """Create or update the local SQLite schema."""
        init_db()
        click.echo("LibraryPro database is ready.")

    @app.cli.command("create-admin")
    @click.option("--username", default="admin", show_default=True)
    @click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
    def create_admin_command(username, password):
        """Create the first administrator account or another admin account."""
        username = username.strip()
        if len(username) < 3 or len(username) > 40:
            raise click.ClickException("Username must contain 3–40 characters.")
        if len(password) < 12:
            raise click.ClickException("Password must be at least 12 characters.")
        db = get_db()
        exists = db.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        if exists:
            raise click.ClickException("That username already exists.")
        db.execute(
            "INSERT INTO users (username, password_hash, role, active) VALUES (?, ?, 'admin', 1)",
            (username, generate_password_hash(password)),
        )
        db.commit()
        click.echo(f"Administrator '{username}' created.")

    @app.cli.command("reset-password")
    @click.option("--username", prompt=True)
    @click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
    def reset_password_command(username, password):
        """Reset a staff password from a trusted local server shell."""
        username = username.strip()
        if len(password) < 12:
            raise click.ClickException("Password must be at least 12 characters.")
        db = get_db()
        user = db.execute(
            "SELECT id FROM users WHERE username=? AND active=1",
            (username,),
        ).fetchone()
        if not user:
            raise click.ClickException("No active account has that username.")
        db.execute(
            "UPDATE users SET password_hash=? WHERE id=?",
            (generate_password_hash(password), user["id"]),
        )
        log_action(user["id"], "account.password_reset", "Password reset from local CLI")
        db.commit()
        click.echo(f"Password reset for '{username}'.")

    return app
