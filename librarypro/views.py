import csv
import hashlib
import io
import os
import sqlite3
import time
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from flask import (
    Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template,
    request, send_from_directory, url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from .auth import login_required, roles_required
from .db import get_db, log_action, set_setting, setting

bp = Blueprint("librarypro", __name__)


def today():
    return date.today().isoformat()


def form_fields(values, specs):
    return [
        {**spec, "value": values.get(spec["name"], spec.get("value", ""))}
        for spec in specs
    ]


def book_fields(book=None):
    book = dict(book or {})
    return form_fields(book, [
        {"name": "title", "label": "Book title", "required": True, "placeholder": "e.g. The Great Gatsby"},
        {"name": "author", "label": "Author", "required": True, "placeholder": "Author or editor"},
        {"name": "isbn", "label": "ISBN", "placeholder": "ISBN-10 or ISBN-13"},
        {"name": "publisher", "label": "Publisher"},
        {"name": "category", "label": "Category", "value": "General"},
        {"name": "published_year", "label": "Publication year", "type": "number", "min": 0, "max": 2200},
        {"name": "shelf_location", "label": "Shelf / location", "placeholder": "e.g. A-03"},
        {"name": "total_copies", "label": "Total copies", "type": "number", "min": 0, "required": True, "value": 1},
    ])


def member_fields(member=None):
    member = dict(member or {})
    return form_fields(member, [
        {"name": "member_code", "label": "Member ID", "required": True, "placeholder": "e.g. MEM-001"},
        {"name": "full_name", "label": "Full name", "required": True},
        {"name": "email", "label": "Email", "type": "email"},
        {"name": "phone", "label": "Phone"},
        {"name": "address", "label": "Address", "type": "textarea"},
        {"name": "status", "label": "Membership status", "type": "select", "options": [("active", "Active"), ("inactive", "Inactive")], "value": "active"},
    ])


def render_form(title, subtitle, fields, action, submit_label="Save record", cancel_url=None):
    return render_template(
        "form.html",
        page_title=title,
        page_subtitle=subtitle,
        fields=fields,
        form_action=action,
        submit_label=submit_label,
        cancel_url=cancel_url or url_for("librarypro.dashboard"),
    )


@bp.get("/")
def index():
    if g.user:
        return redirect(url_for("librarypro.dashboard"))
    return redirect(url_for("librarypro.login"))


def _login_attempt_key(username):
    material = f"{username.casefold()}|{request.remote_addr or 'unknown'}"
    return hashlib.sha256((current_app.secret_key + material).encode("utf-8")).hexdigest()


def _login_lock_remaining(attempt_key):
    row = get_db().execute(
        "SELECT locked_until FROM login_attempts WHERE attempt_key = ?",
        (attempt_key,),
    ).fetchone()
    if not row:
        return 0
    return max(0, int(row["locked_until"] - time.time()))


def _record_login_failure(attempt_key):
    db = get_db()
    now = time.time()
    db.execute("BEGIN IMMEDIATE")
    db.execute(
        "DELETE FROM login_attempts WHERE locked_until < ? AND window_started < ?",
        (now, now - current_app.config["LOGIN_RATE_WINDOW"] - current_app.config["LOGIN_RATE_LOCK"]),
    )
    row = db.execute(
        "SELECT attempts, window_started FROM login_attempts WHERE attempt_key = ?",
        (attempt_key,),
    ).fetchone()
    if not row or now - row["window_started"] > current_app.config["LOGIN_RATE_WINDOW"]:
        attempts = 1
        window_started = now
    else:
        attempts = row["attempts"] + 1
        window_started = row["window_started"]
    locked_until = (
        now + current_app.config["LOGIN_RATE_LOCK"]
        if attempts >= current_app.config["LOGIN_RATE_LIMIT"] else 0
    )
    db.execute(
        """INSERT INTO login_attempts (attempt_key, attempts, window_started, locked_until)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(attempt_key) DO UPDATE SET
             attempts=excluded.attempts,
             window_started=excluded.window_started,
             locked_until=excluded.locked_until""",
        (attempt_key, attempts, window_started, locked_until),
    )
    db.commit()
    return max(0, int(locked_until - now))


def _clear_login_attempts(attempt_key):
    db = get_db()
    db.execute("DELETE FROM login_attempts WHERE attempt_key = ?", (attempt_key,))
    db.commit()


@bp.route("/login", methods=("GET", "POST"))
def login():
    if g.user:
        return redirect(url_for("librarypro.dashboard"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        attempt_key = _login_attempt_key(username)
        remaining = _login_lock_remaining(attempt_key)
        if remaining:
            flash("Sign-in is temporarily locked after repeated failures. Try again later.", "error")
            return render_template("login.html"), 429

        user = get_db().execute(
            "SELECT * FROM users WHERE username = ? AND active = 1",
            (username,),
        ).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            from flask import session
            _clear_login_attempts(attempt_key)
            session.clear()
            session["user_id"] = user["id"]
            session.permanent = True
            session["authenticated_at"] = datetime.utcnow().isoformat(timespec="seconds")
            flash("Welcome back. You are signed in.", "success")
            return redirect(url_for("librarypro.dashboard"))

        remaining = _record_login_failure(attempt_key)
        flash("The username or password was not recognised.", "error")
        return (render_template("login.html"), 429) if remaining else render_template("login.html")
    return render_template("login.html")


@bp.post("/logout")
@login_required
def logout():
    from flask import session
    session.clear()
    flash("You have been signed out.", "success")
    return redirect(url_for("librarypro.login"))


@bp.get("/dashboard")
@login_required
def dashboard():
    db = get_db()
    stats = {
        "titles": db.execute("SELECT COUNT(*) FROM books").fetchone()[0],
        "copies": db.execute("SELECT COALESCE(SUM(total_copies), 0) FROM books").fetchone()[0],
        "available": db.execute("SELECT COALESCE(SUM(available_copies), 0) FROM books").fetchone()[0],
        "members": db.execute("SELECT COUNT(*) FROM members WHERE status = 'active'").fetchone()[0],
        "active_loans": db.execute("SELECT COUNT(*) FROM loans WHERE status = 'active'").fetchone()[0],
        "overdue": db.execute(
            "SELECT COUNT(*) FROM loans WHERE status = 'active' AND due_date < ?", (today(),)
        ).fetchone()[0],
        "outstanding": db.execute(
            "SELECT COALESCE(SUM(amount - paid_amount), 0) FROM fines WHERE status != 'paid'"
        ).fetchone()[0],
    }
    recent = db.execute(
        """SELECT l.id, b.title AS book_title, m.full_name AS member_name,
                  l.issue_date, l.due_date, l.status
           FROM loans l JOIN books b ON b.id=l.book_id
           JOIN members m ON m.id=l.member_id
           ORDER BY l.id DESC LIMIT 7"""
    ).fetchall()
    return render_template("dashboard.html", stats=stats, recent=recent)


@bp.get("/books")
@login_required
def books():
    term = request.args.get("q", "").strip()
    sql = "SELECT * FROM books"
    params = []
    if term:
        sql += " WHERE title LIKE ? OR author LIKE ? OR isbn LIKE ? OR category LIKE ?"
        params = [f"%{term}%"] * 4
    sql += " ORDER BY title COLLATE NOCASE"
    records = get_db().execute(sql, params).fetchall()
    rows = []
    for record in records:
        row = dict(record)
        row["availability"] = f'{record["available_copies"]} / {record["total_copies"]}'
        row["_actions"] = [
            {"label": "Edit", "url": url_for("librarypro.edit_book", book_id=record["id"]), "method": "get"},
            {"label": "Delete", "url": url_for("librarypro.delete_book", book_id=record["id"]), "method": "post", "danger": True},
        ]
        rows.append(row)
    return render_template(
        "list.html", page_title="Book catalogue",
        page_subtitle="Manage titles, copies, authors, categories, and shelf locations.",
        columns=[("title", "Title"), ("author", "Author"), ("category", "Category"),
                 ("isbn", "ISBN"), ("availability", "Available / total"), ("shelf_location", "Shelf")],
        rows=rows, add_url=url_for("librarypro.new_book"), add_label="Add a book",
        search=True, search_value=term, search_placeholder="Search title, author, ISBN, or category",
        empty_title="No books found", empty_text="Add your first title to start building the catalogue.",
    )


@bp.route("/books/new", methods=("GET", "POST"))
@login_required
def new_book():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        author = request.form.get("author", "").strip()
        try:
            total = int(request.form.get("total_copies", "1"))
            year_raw = request.form.get("published_year", "").strip()
            year = int(year_raw) if year_raw else None
            if total < 0 or total > 100000:
                raise ValueError
            if year is not None and not 0 <= year <= 2200:
                raise ValueError
            if not title or not author:
                raise ValueError
        except ValueError:
            flash("Enter a title, author, valid publication year, and a non-negative copy count.", "error")
        else:
            db = get_db()
            db.execute(
                """INSERT INTO books
                   (isbn, title, author, publisher, category, published_year,
                    shelf_location, total_copies, available_copies)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (request.form.get("isbn", "").strip(), title, author,
                 request.form.get("publisher", "").strip(),
                 request.form.get("category", "General").strip() or "General",
                 year, request.form.get("shelf_location", "").strip(), total, total),
            )
            log_action(g.user["id"], "book.created", title)
            db.commit()
            flash("Book added to the catalogue.", "success")
            return redirect(url_for("librarypro.books"))
    return render_form("Add a book", "Create a new catalogue record.", book_fields(), url_for("librarypro.new_book"), "Add book", url_for("librarypro.books"))


@bp.route("/books/<int:book_id>/edit", methods=("GET", "POST"))
@login_required
def edit_book(book_id):
    db = get_db()
    book = db.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    if not book:
        abort(404)
    if request.method == "POST":
        try:
            title = request.form.get("title", "").strip()
            author = request.form.get("author", "").strip()
            total = int(request.form.get("total_copies", "1"))
            year_raw = request.form.get("published_year", "").strip()
            year = int(year_raw) if year_raw else None
            if not title or not author or total < 0 or total > 100000:
                raise ValueError("Enter a title, author, and valid copy count.")
            if year is not None and not 0 <= year <= 2200:
                raise ValueError("Enter a valid publication year.")
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
            if not current:
                raise ValueError("This book record no longer exists.")
            active = db.execute(
                "SELECT COUNT(*) FROM loans WHERE book_id=? AND status='active'", (book_id,)
            ).fetchone()[0]
            if total < active:
                raise ValueError("Total copies cannot be lower than the number currently on loan.")
            db.execute(
                """UPDATE books SET isbn=?, title=?, author=?, publisher=?, category=?,
                   published_year=?, shelf_location=?, total_copies=?, available_copies=? WHERE id=?""",
                (request.form.get("isbn", "").strip(), title, author,
                 request.form.get("publisher", "").strip(),
                 request.form.get("category", "General").strip() or "General",
                 year, request.form.get("shelf_location", "").strip(), total, total-active, book_id),
            )
            log_action(g.user["id"], "book.updated", title)
            db.commit()
            flash("Book details updated.", "success")
            return redirect(url_for("librarypro.books"))
        except ValueError as error:
            if db.in_transaction:
                db.rollback()
            flash(str(error), "error")
            book = {**dict(book), **request.form}
    return render_form("Edit book", "Update catalogue information and copy counts.", book_fields(book), url_for("librarypro.edit_book", book_id=book_id), "Save changes", url_for("librarypro.books"))


@bp.post("/books/<int:book_id>/delete")
@login_required
def delete_book(book_id):
    db = get_db()
    try:
        db.execute("BEGIN IMMEDIATE")
        book = db.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
        if not book:
            db.rollback()
            abort(404)
        loan_count = db.execute(
            "SELECT COUNT(*) FROM loans WHERE book_id=?", (book_id,)
        ).fetchone()[0]
        if loan_count:
            db.rollback()
            flash("This title has loan history and cannot be deleted. Set its copy count to zero instead.", "warning")
        else:
            db.execute("DELETE FROM books WHERE id=?", (book_id,))
            log_action(g.user["id"], "book.deleted", book["title"])
            db.commit()
            flash("Book record deleted.", "success")
    except sqlite3.DatabaseError:
        if db.in_transaction:
            db.rollback()
        raise
    return redirect(url_for("librarypro.books"))


@bp.get("/members")
@login_required
def members():
    term = request.args.get("q", "").strip()
    sql = "SELECT * FROM members"
    params = []
    if term:
        sql += " WHERE full_name LIKE ? OR member_code LIKE ? OR email LIKE ? OR phone LIKE ?"
        params = [f"%{term}%"] * 4
    sql += " ORDER BY full_name COLLATE NOCASE"
    records = get_db().execute(sql, params).fetchall()
    rows = []
    for record in records:
        row = dict(record)
        row["_actions"] = [
            {"label": "History", "url": url_for("librarypro.member_history", member_id=record["id"]), "method": "get"},
            {"label": "Edit", "url": url_for("librarypro.edit_member", member_id=record["id"]), "method": "get"},
        ]
        rows.append(row)
    return render_template(
        "list.html", page_title="Members",
        page_subtitle="Maintain member profiles and control who can borrow library materials.",
        columns=[("member_code", "Member ID"), ("full_name", "Full name"),
                 ("email", "Email"), ("phone", "Phone"), ("joined_on", "Joined"), ("status", "Status")],
        rows=rows, add_url=url_for("librarypro.new_member"), add_label="Add a member",
        search=True, search_value=term, search_placeholder="Search name, member ID, email, or phone",
        empty_title="No members found", empty_text="Register a member to begin issuing books.",
    )


@bp.get("/members/<int:member_id>/history")
@login_required
def member_history(member_id):
    db = get_db()
    member = db.execute("SELECT * FROM members WHERE id=?", (member_id,)).fetchone()
    if not member:
        abort(404)
    records = db.execute(
        """SELECT l.id, b.title AS book_title, b.author, l.issue_date,
                  l.due_date, COALESCE(l.return_date, '—') AS return_date,
                  CASE WHEN l.status='active' AND l.due_date < ? THEN 'overdue'
                       ELSE l.status END AS display_status,
                  l.renewal_count
           FROM loans l JOIN books b ON b.id=l.book_id
           WHERE l.member_id=?
           ORDER BY l.id DESC""",
        (today(), member_id),
    ).fetchall()
    outstanding = db.execute(
        "SELECT COALESCE(SUM(amount-paid_amount),0) FROM fines WHERE member_id=?",
        (member_id,),
    ).fetchone()[0]
    return render_template(
        "list.html",
        page_title=f"Borrowing history — {member['full_name']}",
        page_subtitle=f"{member['member_code']} · {len(records)} loan record(s) · Outstanding fines: {outstanding:.2f}",
        columns=[("book_title", "Book"), ("author", "Author"), ("issue_date", "Issued"),
                 ("due_date", "Due date"), ("return_date", "Returned"),
                 ("renewal_count", "Renewals"), ("display_status", "Status")],
        rows=[dict(record) for record in records],
        add_url=None, search=False,
        empty_title="No borrowing history",
        empty_text="This member has not borrowed any books yet.",
    )


@bp.route("/members/new", methods=("GET", "POST"))
@login_required
def new_member():
    if request.method == "POST":
        code = request.form.get("member_code", "").strip()
        name = request.form.get("full_name", "").strip()
        status = request.form.get("status", "active")
        if not code or not name or status not in {"active", "inactive"}:
            flash("Member ID, full name, and a valid membership status are required.", "error")
        else:
            try:
                db = get_db()
                db.execute(
                    """INSERT INTO members
                       (member_code, full_name, email, phone, address, joined_on, status)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (code, name, request.form.get("email", "").strip(),
                     request.form.get("phone", "").strip(), request.form.get("address", "").strip(),
                     today(), request.form.get("status", "active")),
                )
                log_action(g.user["id"], "member.created", f"{code} · {name}")
                db.commit()
                flash("Member registered.", "success")
                return redirect(url_for("librarypro.members"))
            except sqlite3.IntegrityError:
                flash("That member ID already exists. Choose a unique ID.", "error")
    return render_form("Register a member", "Create a borrower profile.", member_fields(), url_for("librarypro.new_member"), "Register member", url_for("librarypro.members"))


@bp.route("/members/<int:member_id>/edit", methods=("GET", "POST"))
@login_required
def edit_member(member_id):
    db = get_db()
    member = db.execute("SELECT * FROM members WHERE id=?", (member_id,)).fetchone()
    if not member:
        abort(404)
    if request.method == "POST":
        code = request.form.get("member_code", "").strip()
        name = request.form.get("full_name", "").strip()
        status = request.form.get("status", "active")
        if not code or not name or status not in {"active", "inactive"}:
            flash("Member ID, full name, and a valid status are required.", "error")
        else:
            try:
                db.execute(
                    """UPDATE members SET member_code=?, full_name=?, email=?, phone=?,
                       address=?, status=? WHERE id=?""",
                    (code, name, request.form.get("email", "").strip(),
                     request.form.get("phone", "").strip(), request.form.get("address", "").strip(),
                     status, member_id),
                )
                log_action(g.user["id"], "member.updated", f"{code} · {name}")
                db.commit()
                flash("Member profile updated.", "success")
                return redirect(url_for("librarypro.members"))
            except sqlite3.IntegrityError:
                flash("That member ID is already assigned to another member.", "error")
        member = {**dict(member), **request.form}
    return render_form("Edit member", "Update borrower details and membership status.", member_fields(member), url_for("librarypro.edit_member", member_id=member_id), "Save changes", url_for("librarypro.members"))


@bp.get("/loans")
@login_required
def loans():
    state = request.args.get("status", "all")
    query = """SELECT l.*, b.title AS book_title, b.author, m.full_name AS member_name,
                      m.member_code,
                      CASE WHEN l.status='active' AND l.due_date < ? THEN 'overdue'
                           ELSE l.status END AS display_status
               FROM loans l JOIN books b ON b.id=l.book_id
               JOIN members m ON m.id=l.member_id"""
    params = [today()]
    if state == "active":
        query += " WHERE l.status='active'"
    elif state == "overdue":
        query += " WHERE l.status='active' AND l.due_date < ?"
        params.append(today())
    elif state == "returned":
        query += " WHERE l.status='returned'"
    query += " ORDER BY CASE WHEN l.status='active' THEN 0 ELSE 1 END, l.due_date ASC, l.id DESC"
    records = get_db().execute(query, params).fetchall()
    rows = []
    for record in records:
        row = dict(record)
        row["_actions"] = []
        if record["status"] == "active":
            row["_actions"].append({"label": "Return book", "url": url_for("librarypro.return_book", loan_id=record["id"]), "method": "post"})
            if record["due_date"] >= today() and record["renewal_count"] < int(setting("max_renewals", "2")):
                row["_actions"].append({"label": "Renew", "url": url_for("librarypro.renew_loan", loan_id=record["id"]), "method": "post"})
        rows.append(row)
    return render_template(
        "list.html", page_title="Circulation",
        page_subtitle="Issue books, monitor due dates, and record returns.",
        columns=[("book_title", "Book"), ("member_name", "Member"),
                 ("member_code", "Member ID"), ("issue_date", "Issued"),
                 ("due_date", "Due date"), ("renewal_count", "Renewals"), ("display_status", "Status")],
        rows=rows, add_url=url_for("librarypro.new_loan"), add_label="Issue a book",
        search=False, filter_options=[("all", "All loans"), ("active", "Active"), ("overdue", "Overdue"), ("returned", "Returned")],
        filter_value=state, filter_name="status",
        empty_title="No circulation records", empty_text="Issue a book to create the first loan record.",
    )


@bp.route("/loans/new", methods=("GET", "POST"))
@login_required
def new_loan():
    db = get_db()
    loan_period = int(setting("loan_period_days", "14"))
    fields = [
        {"name": "book_id", "label": "Book", "type": "select", "required": True,
         "options": [(str(b["id"]), f'{b["title"]} — {b["author"]} ({b["available_copies"]} available)')
                     for b in db.execute("SELECT id, title, author, available_copies FROM books WHERE available_copies > 0 ORDER BY title").fetchall()]},
        {"name": "member_id", "label": "Member", "type": "select", "required": True,
         "options": [(str(m["id"]), f'{m["member_code"]} — {m["full_name"]}')
                     for m in db.execute("SELECT id, member_code, full_name FROM members WHERE status='active' ORDER BY full_name").fetchall()]},
        {"name": "due_date", "label": "Due date", "type": "date", "required": True,
         "value": (date.today() + timedelta(days=loan_period)).isoformat()},
    ]
    if request.method == "POST":
        try:
            book_id = int(request.form.get("book_id", ""))
            member_id = int(request.form.get("member_id", ""))
            due = date.fromisoformat(request.form.get("due_date", ""))
            db.execute("BEGIN IMMEDIATE")
            book = db.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
            member = db.execute("SELECT * FROM members WHERE id=?", (member_id,)).fetchone()
            if not book or book["available_copies"] < 1:
                raise ValueError("That book is no longer available.")
            if not member or member["status"] != "active":
                raise ValueError("Choose an active member.")
            if due < date.today() or due > date.today() + timedelta(days=365):
                raise ValueError("Choose a due date between today and one year from today.")
            loan_limit = int(setting("max_active_loans_per_member", "5"))
            active_count = db.execute(
                "SELECT COUNT(*) FROM loans WHERE member_id=? AND status='active'",
                (member_id,),
            ).fetchone()[0]
            if active_count >= loan_limit:
                raise ValueError(f"This member has reached the borrowing limit of {loan_limit} active loans.")
            updated = db.execute(
                "UPDATE books SET available_copies=available_copies-1 WHERE id=? AND available_copies > 0",
                (book_id,),
            )
            if updated.rowcount != 1:
                raise ValueError("That book was just issued to another member. Choose another copy.")
            db.execute(
                """INSERT INTO loans (book_id, member_id, issued_by, issue_date, due_date)
                   VALUES (?, ?, ?, ?, ?)""",
                (book_id, member_id, g.user["id"], today(), due.isoformat()),
            )
            log_action(g.user["id"], "loan.issued", f'{book["title"]} → {member["member_code"]}')
            db.commit()
            flash("Book issued successfully.", "success")
            return redirect(url_for("librarypro.loans"))
        except (ValueError, TypeError) as error:
            if db.in_transaction:
                db.rollback()
            flash(str(error) or "Select a valid book, member, and due date.", "error")
    return render_form("Issue a book", "Select an available title and an active member.", fields, url_for("librarypro.new_loan"), "Confirm issue", url_for("librarypro.loans"))


@bp.post("/loans/<int:loan_id>/renew")
@login_required
def renew_loan(loan_id):
    db = get_db()
    try:
        db.execute("BEGIN IMMEDIATE")
        loan = db.execute(
            """SELECT l.*, m.member_code, m.status AS member_status, b.title AS book_title
               FROM loans l JOIN members m ON m.id=l.member_id
               JOIN books b ON b.id=l.book_id WHERE l.id=?""",
            (loan_id,),
        ).fetchone()
        if not loan or loan["status"] != "active":
            raise ValueError("Only an active loan can be renewed.")
        if loan["member_status"] != "active":
            raise ValueError("This member account is inactive.")
        if loan["due_date"] < today():
            raise ValueError("Overdue books must be returned before renewal.")
        max_renewals = int(setting("max_renewals", "2"))
        if loan["renewal_count"] >= max_renewals:
            raise ValueError(f"This loan has reached the renewal limit of {max_renewals}.")
        extra_days = int(setting("loan_period_days", "14"))
        new_due = (date.fromisoformat(loan["due_date"]) + timedelta(days=extra_days)).isoformat()
        db.execute(
            """UPDATE loans SET due_date=?, renewal_count=renewal_count+1
               WHERE id=? AND status='active' AND renewal_count=?""",
            (new_due, loan_id, loan["renewal_count"]),
        )
        log_action(g.user["id"], "loan.renewed", f'{loan["book_title"]} · {loan["member_code"]} · due {new_due}')
        db.commit()
        flash(f"Loan renewed. New due date: {new_due}.", "success")
    except ValueError as error:
        if db.in_transaction:
            db.rollback()
        flash(str(error), "warning")
    return redirect(url_for("librarypro.loans"))


@bp.post("/loans/<int:loan_id>/return")
@login_required
def return_book(loan_id):
    db = get_db()
    loan = db.execute(
        """SELECT l.*, b.title AS book_title, m.member_code, m.full_name
           FROM loans l JOIN books b ON b.id=l.book_id
           JOIN members m ON m.id=l.member_id WHERE l.id=?""",
        (loan_id,),
    ).fetchone()
    if not loan:
        abort(404)
    if loan["status"] != "active":
        flash("This loan has already been returned.", "warning")
        return redirect(url_for("librarypro.loans"))
    due = date.fromisoformat(loan["due_date"])
    late_days = max((date.today() - due).days, 0)
    rate = float(setting("fine_per_day", "10"))
    amount = round(late_days * rate, 2)
    try:
        db.execute("BEGIN IMMEDIATE")
        updated = db.execute(
            "UPDATE loans SET status='returned', return_date=? WHERE id=? AND status='active'",
            (today(), loan_id),
        )
        if updated.rowcount != 1:
            db.rollback()
            flash("This loan was already returned by another staff member.", "warning")
            return redirect(url_for("librarypro.loans"))
        db.execute(
            "UPDATE books SET available_copies=MIN(total_copies, available_copies+1) WHERE id=?",
            (loan["book_id"],),
        )
        if amount > 0:
            db.execute(
                "INSERT INTO fines (loan_id, member_id, amount, paid_amount, status) VALUES (?, ?, ?, 0, 'unpaid')",
                (loan_id, loan["member_id"], amount),
            )
        log_action(g.user["id"], "loan.returned", f'{loan["book_title"]} · {late_days} late days · fine {amount:.2f}')
        db.commit()
    except Exception:
        db.rollback()
        raise
    if amount:
        flash(f"Book returned. A fine of {amount:.2f} was recorded for {late_days} overdue day(s).", "warning")
    else:
        flash("Book returned. No overdue fine was due.", "success")
    return redirect(url_for("librarypro.loans"))


@bp.get("/fines")
@login_required
def fines():
    records = get_db().execute(
        """SELECT f.*, m.full_name AS member_name, m.member_code, b.title AS book_title,
                  ROUND(f.amount-f.paid_amount, 2) AS remaining
           FROM fines f JOIN members m ON m.id=f.member_id
           JOIN loans l ON l.id=f.loan_id JOIN books b ON b.id=l.book_id
           ORDER BY CASE WHEN f.status='paid' THEN 1 ELSE 0 END, f.created_at DESC"""
    ).fetchall()
    rows = []
    for record in records:
        row = dict(record)
        row["_actions"] = []
        if record["status"] != "paid":
            row["_actions"].append({"label": "Record payment", "url": url_for("librarypro.pay_fine", fine_id=record["id"]), "method": "get"})
        rows.append(row)
    return render_template(
        "list.html", page_title="Fines",
        page_subtitle="Review late-return charges and record settlements.",
        columns=[("member_code", "Member ID"), ("member_name", "Member"), ("book_title", "Book"),
                 ("amount", "Fine"), ("paid_amount", "Paid"), ("remaining", "Remaining"), ("status", "Status")],
        rows=rows, add_url=None, search=False,
        empty_title="No fines recorded", empty_text="Overdue fines appear here when late books are returned.",
    )


@bp.route("/fines/<int:fine_id>/pay", methods=("GET", "POST"))
@login_required
def pay_fine(fine_id):
    db = get_db()
    fine = db.execute(
        """SELECT f.*, m.full_name AS member_name, m.member_code, b.title AS book_title
           FROM fines f JOIN members m ON m.id=f.member_id
           JOIN loans l ON l.id=f.loan_id JOIN books b ON b.id=l.book_id
           WHERE f.id=?""",
        (fine_id,),
    ).fetchone()
    if not fine:
        abort(404)
    remaining = round(fine["amount"] - fine["paid_amount"], 2)
    if remaining <= 0:
        flash("This fine has already been settled.", "warning")
        return redirect(url_for("librarypro.fines"))

    if request.method == "POST":
        try:
            payment = Decimal(request.form.get("amount", "").strip()).quantize(Decimal("0.01"))
            method = request.form.get("method", "cash")
            reference = request.form.get("reference", "").strip()[:120]
            if payment <= 0 or payment > Decimal(str(remaining)):
                raise ValueError("Enter a payment greater than zero and no greater than the remaining balance.")
            if method not in {"cash", "bank_transfer", "card", "other"}:
                raise ValueError("Select a valid payment method.")
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT * FROM fines WHERE id=?", (fine_id,)).fetchone()
            current_remaining = round(current["amount"] - current["paid_amount"], 2)
            if float(payment) > current_remaining + 0.001:
                raise ValueError("The balance changed before this payment was recorded. Refresh and try again.")
            new_paid = round(current["paid_amount"] + float(payment), 2)
            new_status = "paid" if new_paid >= round(current["amount"], 2) else "partial"
            db.execute(
                """INSERT INTO fine_payments (fine_id, amount, received_by, method, reference)
                   VALUES (?, ?, ?, ?, ?)""",
                (fine_id, float(payment), g.user["id"], method, reference),
            )
            db.execute(
                """UPDATE fines SET paid_amount=?, status=?, paid_at=CASE WHEN ?='paid'
                   THEN CURRENT_TIMESTAMP ELSE paid_at END WHERE id=?""",
                (new_paid, new_status, new_status, fine_id),
            )
            log_action(g.user["id"], "fine.payment_received", f"Fine #{fine_id} · {float(payment):.2f} · {method}")
            db.commit()
            flash(f"Payment of {float(payment):.2f} recorded. Remaining balance: {round(current_remaining-float(payment), 2):.2f}.", "success")
            return redirect(url_for("librarypro.fines"))
        except (InvalidOperation, ValueError) as error:
            if db.in_transaction:
                db.rollback()
            flash(str(error) or "Enter a valid payment amount.", "error")

    payments = db.execute(
        """SELECT p.*, u.username AS received_by_name FROM fine_payments p
           LEFT JOIN users u ON u.id=p.received_by WHERE p.fine_id=?
           ORDER BY p.id DESC""",
        (fine_id,),
    ).fetchall()
    return render_template("fine_payment.html", fine=fine, remaining=remaining, payments=payments)


@bp.get("/reports")
@login_required
def reports():
    db = get_db()
    summary = {
        "titles": db.execute("SELECT COUNT(*) FROM books").fetchone()[0],
        "copies": db.execute("SELECT COALESCE(SUM(total_copies),0) FROM books").fetchone()[0],
        "available": db.execute("SELECT COALESCE(SUM(available_copies),0) FROM books").fetchone()[0],
        "members": db.execute("SELECT COUNT(*) FROM members").fetchone()[0],
        "active_members": db.execute("SELECT COUNT(*) FROM members WHERE status='active'").fetchone()[0],
        "loans_all": db.execute("SELECT COUNT(*) FROM loans").fetchone()[0],
        "loans_active": db.execute("SELECT COUNT(*) FROM loans WHERE status='active'").fetchone()[0],
        "loans_overdue": db.execute(
            "SELECT COUNT(*) FROM loans WHERE status='active' AND due_date < ?", (today(),)
        ).fetchone()[0],
        "fine_total": db.execute("SELECT COALESCE(SUM(amount),0) FROM fines").fetchone()[0],
        "fine_paid": db.execute("SELECT COALESCE(SUM(paid_amount),0) FROM fines").fetchone()[0],
        "fine_outstanding": db.execute(
            "SELECT COALESCE(SUM(amount-paid_amount),0) FROM fines"
        ).fetchone()[0],
        "payments_count": db.execute("SELECT COUNT(*) FROM fine_payments").fetchone()[0],
    }
    categories = db.execute(
        """SELECT category, COUNT(*) AS titles, SUM(total_copies) AS copies,
                  SUM(available_copies) AS available
           FROM books GROUP BY category ORDER BY titles DESC, category"""
    ).fetchall()
    popular = db.execute(
        """SELECT b.title, b.author, COUNT(l.id) AS issue_count
           FROM books b LEFT JOIN loans l ON l.book_id=b.id
           GROUP BY b.id ORDER BY issue_count DESC, b.title LIMIT 8"""
    ).fetchall()
    monthly_loans = db.execute(
        """SELECT substr(issue_date, 1, 7) AS month, COUNT(*) AS issues
           FROM loans GROUP BY substr(issue_date, 1, 7)
           ORDER BY month DESC LIMIT 6"""
    ).fetchall()
    payments_by_method = db.execute(
        """SELECT method, COUNT(*) AS payment_count, SUM(amount) AS total
           FROM fine_payments GROUP BY method ORDER BY total DESC"""
    ).fetchall()
    recent_audit = db.execute(
        """SELECT a.action, a.details, a.created_at,
                  COALESCE(u.username, 'Removed staff account') AS username
           FROM audit_log a LEFT JOIN users u ON u.id=a.user_id
           ORDER BY a.id DESC LIMIT 6"""
    ).fetchall()
    return render_template(
        "reports.html", summary=summary, categories=categories,
        popular=popular, monthly_loans=monthly_loans,
        payments_by_method=payments_by_method, recent_audit=recent_audit,
    )


@bp.get("/reports/export.csv")
@login_required
def export_report():
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Loan ID", "Book", "Author", "Member ID", "Member", "Issue date", "Due date", "Return date", "Status"])
    rows = get_db().execute(
        """SELECT l.id, b.title, b.author, m.member_code, m.full_name,
                  l.issue_date, l.due_date, COALESCE(l.return_date, ''),
                  CASE WHEN l.status='active' AND l.due_date < ? THEN 'overdue' ELSE l.status END
           FROM loans l JOIN books b ON b.id=l.book_id JOIN members m ON m.id=l.member_id
           ORDER BY l.id DESC""",
        (today(),),
    ).fetchall()
    def safe_csv_cell(value):
        if isinstance(value, str) and value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
            return "'" + value
        return value

    writer.writerows([safe_csv_cell(value) for value in row] for row in rows)
    from flask import Response
    return Response(
        output.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=librarypro-loans.csv"},
    )


@bp.route("/settings", methods=("GET", "POST"))
@roles_required("admin")
def settings_page():
    if request.method == "POST":
        try:
            days = int(request.form.get("loan_period_days", "14"))
            fine = Decimal(request.form.get("fine_per_day", "10")).quantize(Decimal("0.01"))
            name = request.form.get("library_name", "").strip()
            loan_limit = int(request.form.get("max_active_loans_per_member", "5"))
            renewals = int(request.form.get("max_renewals", "2"))
            if not 1 <= days <= 365 or fine < 0 or fine > 100000 or not name:
                raise ValueError
            if not 1 <= loan_limit <= 100 or not 0 <= renewals <= 20:
                raise ValueError
        except (ValueError, InvalidOperation):
            flash("Check the library name, loan period, fine rate, borrowing limit, and renewal limit.", "error")
        else:
            set_setting("loan_period_days", days)
            set_setting("fine_per_day", fine)
            set_setting("library_name", name[:100])
            set_setting("max_active_loans_per_member", loan_limit)
            set_setting("max_renewals", renewals)
            log_action(g.user["id"], "settings.updated", f"loan={days} days; fine={fine}; member_limit={loan_limit}; renewals={renewals}")
            get_db().commit()
            flash("Library settings saved.", "success")
            return redirect(url_for("librarypro.settings_page"))
    backups = sorted(
        [p.name for p in Path(current_app.config["BACKUP_DIR"]).glob("librarypro-*.sqlite3") if p.is_file()],
        reverse=True,
    )
    return render_template(
        "settings.html",
        library_name=setting("library_name", "LibraryPro Library"),
        loan_period_days=setting("loan_period_days", "14"),
        fine_per_day=setting("fine_per_day", "10"),
        max_active_loans_per_member=setting("max_active_loans_per_member", "5"),
        max_renewals=setting("max_renewals", "2"),
        backups=backups,
    )


@bp.post("/backups")
@roles_required("admin")
def create_backup():
    database_path = current_app.config["DATABASE"]
    if database_path == ":memory:" or not os.path.exists(database_path):
        flash("There is no on-disk database file to back up yet.", "warning")
        return redirect(url_for("librarypro.settings_page"))
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    filename = f"librarypro-{timestamp}.sqlite3"
    destination = os.path.join(current_app.config["BACKUP_DIR"], filename)
    source = sqlite3.connect(database_path, timeout=15)
    target = sqlite3.connect(destination)
    try:
        source.backup(target)
        target.commit()
    finally:
        target.close()
        source.close()
    log_action(g.user["id"], "backup.created", filename)
    get_db().commit()
    flash(f"Database backup created: {filename}", "success")
    return redirect(url_for("librarypro.settings_page"))


@bp.get("/backups/<path:filename>")
@roles_required("admin")
def download_backup(filename):
    safe_name = secure_filename(filename)
    if safe_name != filename or not safe_name.startswith("librarypro-") or not safe_name.endswith(".sqlite3"):
        abort(404)
    return send_from_directory(current_app.config["BACKUP_DIR"], safe_name, as_attachment=True)


@bp.get("/users")
@roles_required("admin")
def users():
    records = get_db().execute(
        "SELECT id, username, role, active, created_at FROM users ORDER BY username"
    ).fetchall()
    rows = []
    for record in records:
        row = dict(record)
        row["_actions"] = []
        if record["id"] != g.user["id"] and record["active"]:
            row["_actions"].append({"label": "Deactivate", "url": url_for("librarypro.deactivate_user", user_id=record["id"]), "method": "post", "danger": True})
        rows.append(row)
    return render_template(
        "list.html", page_title="Staff accounts",
        page_subtitle="Create staff sign-ins and assign administrator or librarian access.",
        columns=[("username", "Username"), ("role", "Role"), ("active", "Active"), ("created_at", "Created")],
        rows=rows, add_url=url_for("librarypro.new_user"), add_label="Add staff account",
        search=False, empty_title="No staff accounts", empty_text="Create a staff account when another person needs access.",
    )


@bp.route("/users/new", methods=("GET", "POST"))
@roles_required("admin")
def new_user():
    fields = [
        {"name": "username", "label": "Username", "required": True, "minlength": 3, "maxlength": 40},
        {"name": "password", "label": "Account password (12+ characters)", "type": "password", "required": True, "minlength": 12},
        {"name": "role", "label": "Access role", "type": "select", "required": True,
         "options": [("librarian", "Librarian"), ("admin", "Administrator")], "value": "librarian"},
    ]
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        role = request.form.get("role", "librarian")
        if len(username) < 3 or len(username) > 40 or len(password) < 12 or role not in {"admin", "librarian"}:
            flash("Use a 3–40 character username, a password of at least 12 characters, and a valid role.", "error")
            fields = form_fields(request.form, fields)
            for field in fields:
                if field["name"] == "password":
                    field["value"] = ""
        else:
            try:
                db = get_db()
                db.execute(
                    "INSERT INTO users (username, password_hash, role, active) VALUES (?, ?, ?, 1)",
                    (username, generate_password_hash(password), role),
                )
                log_action(g.user["id"], "user.created", f"{username} · {role}")
                db.commit()
                flash("Staff account created.", "success")
                return redirect(url_for("librarypro.users"))
            except sqlite3.IntegrityError:
                flash("That username is already in use.", "error")
                fields = form_fields(request.form, fields)
                for field in fields:
                    if field["name"] == "password":
                        field["value"] = ""
    return render_form("Add staff account", "Create a separate sign-in for a member of staff.", fields, url_for("librarypro.new_user"), "Create account", url_for("librarypro.users"))


@bp.post("/users/<int:user_id>/deactivate")
@roles_required("admin")
def deactivate_user(user_id):
    if user_id == g.user["id"]:
        flash("You cannot deactivate the account you are currently using.", "warning")
    else:
        db = get_db()
        try:
            db.execute("BEGIN IMMEDIATE")
            user = db.execute(
                "SELECT id, username, role, active FROM users WHERE id=?",
                (user_id,),
            ).fetchone()
            if not user:
                abort(404)
            active_admins = db.execute(
                "SELECT COUNT(*) FROM users WHERE active=1 AND role='admin'"
            ).fetchone()[0]
            if user["active"] and user["role"] == "admin" and active_admins <= 1:
                db.rollback()
                flash("The last active administrator cannot be deactivated. Create another administrator first.", "error")
            else:
                db.execute("UPDATE users SET active=0 WHERE id=? AND active=1", (user_id,))
                log_action(g.user["id"], "user.deactivated", user["username"])
                db.commit()
                flash("Staff account deactivated. Its previous records remain intact.", "success")
        except sqlite3.DatabaseError:
            if db.in_transaction:
                db.rollback()
            raise
    return redirect(url_for("librarypro.users"))


@bp.post("/backups/<path:filename>/restore")
@roles_required("admin")
def restore_backup(filename):
    backup_dir = Path(current_app.config["BACKUP_DIR"]).resolve()
    safe_name = secure_filename(filename)
    backup_path = (backup_dir / safe_name).resolve()
    if (
        safe_name != filename
        or not safe_name.startswith("librarypro-")
        or not safe_name.endswith(".sqlite3")
        or backup_path.parent != backup_dir
        or not backup_path.is_file()
    ):
        abort(404)

    required_tables = {
        "users", "books", "members", "loans", "fines", "fine_payments",
        "settings", "audit_log", "login_attempts",
    }
    try:
        source_uri = backup_path.as_uri() + "?mode=ro"
        source = sqlite3.connect(source_uri, uri=True, timeout=15)
        try:
            integrity = source.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise ValueError("The selected backup failed its SQLite integrity check.")
            foreign_key_errors = source.execute("PRAGMA foreign_key_check").fetchall()
            if foreign_key_errors:
                raise ValueError("The selected backup contains invalid foreign-key references.")
            tables = {
                row[0] for row in source.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if not required_tables.issubset(tables):
                raise ValueError("This backup is incomplete or belongs to an older incompatible LibraryPro version.")
            administrators = source.execute(
                "SELECT COUNT(*) FROM users WHERE active=1 AND role='admin'"
            ).fetchone()[0]
            if administrators < 1:
                raise ValueError("The backup has no active administrator account and cannot be restored.")
            db = get_db()
            recovery_name = f"librarypro-pre-restore-{datetime.utcnow().strftime('%Y%m%d-%H%M%S-%f')}.sqlite3"
            recovery_path = backup_dir / recovery_name
            recovery = sqlite3.connect(str(recovery_path))
            try:
                db.backup(recovery)
                recovery.commit()
            finally:
                recovery.close()
            source.backup(db)
            db.commit()
            db.execute("PRAGMA foreign_keys=ON")
            restored_user = db.execute(
                "SELECT id FROM users WHERE id=? AND active=1",
                (g.user["id"],),
            ).fetchone()
            log_action(
                restored_user["id"] if restored_user else None,
                "backup.restored",
                f"{safe_name}; recovery={recovery_name}",
            )
            db.commit()
        finally:
            source.close()
    except (sqlite3.DatabaseError, OSError, ValueError) as error:
        if "db" in locals() and db.in_transaction:
            db.rollback()
        flash(f"Restore was cancelled: {error}", "error")
        return redirect(url_for("librarypro.settings_page"))

    flash(f"Backup restored successfully. A pre-restore recovery copy was saved as {recovery_name}.", "success")
    return redirect(url_for("librarypro.settings_page"))


@bp.route("/account/password", methods=("GET", "POST"))
@login_required
def change_password():
    if request.method == "POST":
        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirmation = request.form.get("confirm_password", "")
        row = get_db().execute(
            "SELECT password_hash FROM users WHERE id=? AND active=1",
            (g.user["id"],),
        ).fetchone()
        if not row or not check_password_hash(row["password_hash"], current_password):
            flash("Your current password was not recognised.", "error")
        elif len(new_password) < 12:
            flash("Your new password must contain at least 12 characters.", "error")
        elif new_password != confirmation:
            flash("The new password and confirmation do not match.", "error")
        elif check_password_hash(row["password_hash"], new_password):
            flash("Choose a new password that is different from your current password.", "error")
        else:
            db = get_db()
            db.execute(
                "UPDATE users SET password_hash=? WHERE id=?",
                (generate_password_hash(new_password), g.user["id"]),
            )
            log_action(g.user["id"], "account.password_changed", g.user["username"])
            db.commit()
            from flask import session
            user_id = g.user["id"]
            session.clear()
            session["user_id"] = user_id
            session.permanent = True
            session["authenticated_at"] = datetime.utcnow().isoformat(timespec="seconds")
            flash("Your password has been changed.", "success")
            return redirect(url_for("librarypro.dashboard"))
    return render_template("password_change.html")


@bp.get("/health")
def health():
    try:
        get_db().execute("SELECT 1").fetchone()
    except sqlite3.DatabaseError:
        return jsonify({"status": "unavailable"}), 503
    return jsonify({"status": "ok"}), 200


@bp.get("/audit")
@roles_required("admin")
def audit_log():
    records = get_db().execute(
        """SELECT a.id, a.action, a.details, a.created_at,
                  COALESCE(u.username, 'Removed staff account') AS username
           FROM audit_log a LEFT JOIN users u ON u.id=a.user_id
           ORDER BY a.id DESC LIMIT 250"""
    ).fetchall()
    rows = [dict(record) for record in records]
    return render_template(
        "list.html",
        page_title="Audit log",
        page_subtitle="Recent staff actions and operational changes (latest 250 entries).",
        columns=[("created_at", "Timestamp"), ("username", "Staff"), ("action", "Action"), ("details", "Details")],
        rows=rows, add_url=None, search=False,
        empty_title="No audit events yet",
        empty_text="Staff actions will be recorded here as the library is used.",
    )


