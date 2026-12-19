import csv
import io
import os
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

from flask import (
    Blueprint, abort, current_app, flash, g, redirect, render_template,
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


@bp.route("/login", methods=("GET", "POST"))
def login():
    if g.user:
        return redirect(url_for("librarypro.dashboard"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = get_db().execute(
            "SELECT * FROM users WHERE username = ? AND active = 1",
            (username,),
        ).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            from flask import session
            session.clear()
            session["user_id"] = user["id"]
            flash("Welcome back. You are signed in.", "success")
            return redirect(url_for("librarypro.dashboard"))
        flash("The username or password was not recognised.", "error")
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
        title = request.form.get("title", "").strip()
        author = request.form.get("author", "").strip()
        try:
            total = int(request.form.get("total_copies", "1"))
            year_raw = request.form.get("published_year", "").strip()
            year = int(year_raw) if year_raw else None
            active = db.execute(
                "SELECT COUNT(*) FROM loans WHERE book_id = ? AND status = 'active'", (book_id,)
            ).fetchone()[0]
            if not title or not author or total < active or total > 100000:
                raise ValueError
            if year is not None and not 0 <= year <= 2200:
                raise ValueError
        except ValueError:
            flash("Check the required fields. Total copies cannot be lower than copies currently on loan.", "error")
        else:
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
        book = {**dict(book), **request.form}
    return render_form("Edit book", "Update catalogue information and copy counts.", book_fields(book), url_for("librarypro.edit_book", book_id=book_id), "Save changes", url_for("librarypro.books"))


@bp.post("/books/<int:book_id>/delete")
@login_required
def delete_book(book_id):
    db = get_db()
    book = db.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
    if not book:
        abort(404)
    loan_count = db.execute("SELECT COUNT(*) FROM loans WHERE book_id=?", (book_id,)).fetchone()[0]
    if loan_count:
        flash("This title has loan history and cannot be deleted. Set its copy count to zero instead.", "warning")
    else:
        db.execute("DELETE FROM books WHERE id=?", (book_id,))
        log_action(g.user["id"], "book.deleted", book["title"])
        db.commit()
        flash("Book record deleted.", "success")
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
        row["_actions"] = [{"label": "Edit", "url": url_for("librarypro.edit_member", member_id=record["id"]), "method": "get"}]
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
        rows.append(row)
    return render_template(
        "list.html", page_title="Circulation",
        page_subtitle="Issue books, monitor due dates, and record returns.",
        columns=[("book_title", "Book"), ("member_name", "Member"),
                 ("member_code", "Member ID"), ("issue_date", "Issued"),
                 ("due_date", "Due date"), ("display_status", "Status")],
        rows=rows, add_url=url_for("librarypro.new_loan"), add_label="Issue a book",
        search=False, filter_options=[("all", "All loans"), ("active", "Active"), ("overdue", "Overdue"), ("returned", "Returned")],
        filter_value=state, filter_name="status",
        empty_title="No circulation records", empty_text="Issue a book to create the first loan record.",
    )


@bp.route("/loans/new", methods=("GET", "POST"))
@login_required
def new_loan():
    db = get_db()
    available_books = db.execute(
        "SELECT id, title, author, available_copies FROM books WHERE available_copies > 0 ORDER BY title"
    ).fetchall()
    active_members = db.execute(
        "SELECT id, member_code, full_name FROM members WHERE status='active' ORDER BY full_name"
    ).fetchall()
    fields = [
        {"name": "book_id", "label": "Book", "type": "select", "required": True,
         "options": [(str(b["id"]), f'{b["title"]} — {b["author"]} ({b["available_copies"]} available)') for b in available_books]},
        {"name": "member_id", "label": "Member", "type": "select", "required": True,
         "options": [(str(m["id"]), f'{m["member_code"]} — {m["full_name"]}') for m in active_members]},
        {"name": "due_date", "label": "Due date", "type": "date", "required": True,
         "value": (date.today() + timedelta(days=int(setting("loan_period_days", "14")))).isoformat()},
    ]
    if request.method == "POST":
        try:
            book_id = int(request.form.get("book_id", ""))
            member_id = int(request.form.get("member_id", ""))
            due = date.fromisoformat(request.form.get("due_date", ""))
            book = db.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchone()
            member = db.execute("SELECT * FROM members WHERE id=?", (member_id,)).fetchone()
            if not book or book["available_copies"] < 1:
                raise ValueError("That book is no longer available.")
            if not member or member["status"] != "active":
                raise ValueError("Choose an active member.")
            if due < date.today() or due > date.today() + timedelta(days=365):
                raise ValueError("Choose a due date between today and one year from today.")
            db.execute(
                """INSERT INTO loans (book_id, member_id, issued_by, issue_date, due_date)
                   VALUES (?, ?, ?, ?, ?)""",
                (book_id, member_id, g.user["id"], today(), due.isoformat()),
            )
            db.execute("UPDATE books SET available_copies=available_copies-1 WHERE id=?", (book_id,))
            log_action(g.user["id"], "loan.issued", f'{book["title"]} → {member["member_code"]}')
            db.commit()
            flash("Book issued successfully.", "success")
            return redirect(url_for("librarypro.loans"))
        except (ValueError, TypeError) as error:
            flash(str(error) or "Select a valid book, member, and due date.", "error")
    return render_form("Issue a book", "Select an available title and an active member.", fields, url_for("librarypro.new_loan"), "Confirm issue", url_for("librarypro.loans"))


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
            row["_actions"].append({"label": "Record full payment", "url": url_for("librarypro.pay_fine", fine_id=record["id"]), "method": "post"})
        rows.append(row)
    return render_template(
        "list.html", page_title="Fines",
        page_subtitle="Review late-return charges and record settlements.",
        columns=[("member_code", "Member ID"), ("member_name", "Member"), ("book_title", "Book"),
                 ("amount", "Fine"), ("paid_amount", "Paid"), ("remaining", "Remaining"), ("status", "Status")],
        rows=rows, add_url=None, search=False,
        empty_title="No fines recorded", empty_text="Overdue fines appear here when late books are returned.",
    )


@bp.post("/fines/<int:fine_id>/pay")
@login_required
def pay_fine(fine_id):
    db = get_db()
    fine = db.execute("SELECT * FROM fines WHERE id=?", (fine_id,)).fetchone()
    if not fine:
        abort(404)
    remaining = round(fine["amount"] - fine["paid_amount"], 2)
    if remaining <= 0:
        flash("This fine has already been settled.", "warning")
    else:
        db.execute(
            "UPDATE fines SET paid_amount=amount, status='paid', paid_at=CURRENT_TIMESTAMP WHERE id=?",
            (fine_id,),
        )
        log_action(g.user["id"], "fine.paid", f"Fine #{fine_id} · {remaining:.2f}")
        db.commit()
        flash(f"Payment of {remaining:.2f} recorded.", "success")
    return redirect(url_for("librarypro.fines"))


@bp.get("/reports")
@login_required
def reports():
    db = get_db()
    summary = {
        "titles": db.execute("SELECT COUNT(*) FROM books").fetchone()[0],
        "copies": db.execute("SELECT COALESCE(SUM(total_copies),0) FROM books").fetchone()[0],
        "members": db.execute("SELECT COUNT(*) FROM members").fetchone()[0],
        "loans_all": db.execute("SELECT COUNT(*) FROM loans").fetchone()[0],
        "loans_active": db.execute("SELECT COUNT(*) FROM loans WHERE status='active'").fetchone()[0],
        "loans_overdue": db.execute(
            "SELECT COUNT(*) FROM loans WHERE status='active' AND due_date < ?", (today(),)
        ).fetchone()[0],
        "fine_total": db.execute("SELECT COALESCE(SUM(amount),0) FROM fines").fetchone()[0],
        "fine_paid": db.execute("SELECT COALESCE(SUM(paid_amount),0) FROM fines").fetchone()[0],
    }
    categories = db.execute(
        "SELECT category, COUNT(*) AS titles, SUM(total_copies) AS copies FROM books GROUP BY category ORDER BY titles DESC"
    ).fetchall()
    popular = db.execute(
        """SELECT b.title, b.author, COUNT(l.id) AS issue_count
           FROM books b LEFT JOIN loans l ON l.book_id=b.id
           GROUP BY b.id ORDER BY issue_count DESC, b.title LIMIT 8"""
    ).fetchall()
    return render_template("reports.html", summary=summary, categories=categories, popular=popular)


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
    writer.writerows(rows)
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
            fine = float(request.form.get("fine_per_day", "10"))
            name = request.form.get("library_name", "").strip()
            if not 1 <= days <= 365 or not 0 <= fine <= 100000 or not name:
                raise ValueError
        except ValueError:
            flash("Enter a library name, a loan period from 1–365 days, and a valid non-negative fine rate.", "error")
        else:
            set_setting("loan_period_days", days)
            set_setting("fine_per_day", f"{fine:.2f}")
            set_setting("library_name", name[:100])
            log_action(g.user["id"], "settings.updated", f"loan={days} days; fine={fine:.2f}")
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
        backups=backups,
    )


@bp.post("/backups")
@roles_required("admin")
def create_backup():
    database_path = current_app.config["DATABASE"]
    if database_path == ":memory:" or not os.path.exists(database_path):
        flash("There is no on-disk database file to back up yet.", "warning")
        return redirect(url_for("librarypro.settings_page"))
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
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
        {"name": "password", "label": "Temporary password (12+ characters)", "type": "password", "required": True, "minlength": 12},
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
    return render_form("Add staff account", "Create a separate sign-in for a member of staff.", fields, url_for("librarypro.new_user"), "Create account", url_for("librarypro.users"))


@bp.post("/users/<int:user_id>/deactivate")
@roles_required("admin")
def deactivate_user(user_id):
    if user_id == g.user["id"]:
        flash("You cannot deactivate the account you are currently using.", "warning")
    else:
        db = get_db()
        user = db.execute("SELECT username FROM users WHERE id=?", (user_id,)).fetchone()
        if not user:
            abort(404)
        db.execute("UPDATE users SET active=0 WHERE id=?", (user_id,))
        log_action(g.user["id"], "user.deactivated", user["username"])
        db.commit()
        flash("Staff account deactivated. Its previous records remain intact.", "success")
    return redirect(url_for("librarypro.users"))
