import os
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta

from werkzeug.security import generate_password_hash

from librarypro import create_app
from librarypro.db import get_db, set_setting


class LibraryProTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.backup_dir = os.path.join(self.temp_dir.name, "backups")
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-secret-key-for-librarypro",
            "DATABASE": os.path.join(self.temp_dir.name, "test.sqlite3"),
            "BACKUP_DIR": self.backup_dir,
            "WTF_CSRF_ENABLED": True,
        })
        self.client = self.app.test_client()
        with self.app.app_context():
            self.add_user("admin", "correct-horse-battery-staple", "admin")

    def tearDown(self):
        self.temp_dir.cleanup()

    def add_user(self, username, password, role="librarian"):
        db = get_db()
        db.execute(
            "INSERT INTO users (username, password_hash, role, active) VALUES (?, ?, ?, 1)",
            (username, generate_password_hash(password), role),
        )
        db.commit()

    def set_csrf(self, client=None):
        client = client or self.client
        with client.session_transaction() as session:
            session["csrf_token"] = "test-csrf-token"

    def post(self, path, data=None, client=None):
        client = client or self.client
        self.set_csrf(client)
        payload = dict(data or {})
        payload["csrf_token"] = "test-csrf-token"
        return client.post(path, data=payload, follow_redirects=True)

    def login(self, username="admin", password="correct-horse-battery-staple", client=None):
        client = client or self.client
        response = self.post(
            "/login", {"username": username, "password": password}, client=client
        )
        self.assertEqual(response.status_code, 200)
        with client.session_transaction() as session:
            self.assertIn("user_id", session)

    def create_book(self, title="The Test Book", copies=1, client=None):
        self.post("/books/new", {
            "title": title, "author": "A. Writer", "isbn": "",
            "publisher": "Test Press", "category": "Fiction", "published_year": "2020",
            "shelf_location": "A-01", "total_copies": str(copies),
        }, client=client)
        with self.app.app_context():
            return get_db().execute(
                "SELECT id FROM books WHERE title=?", (title,)
            ).fetchone()["id"]

    def create_member(self, code="MEM-001", name="Test Member", client=None):
        self.post("/members/new", {
            "member_code": code, "full_name": name,
            "email": "member@example.test", "phone": "0000000000",
            "address": "Library Street", "status": "active",
        }, client=client)
        with self.app.app_context():
            return get_db().execute(
                "SELECT id FROM members WHERE member_code=?", (code,)
            ).fetchone()["id"]

    def issue(self, book_id, member_id, client=None, due_date=None):
        return self.post("/loans/new", {
            "book_id": str(book_id),
            "member_id": str(member_id),
            "due_date": due_date or (date.today() + timedelta(days=7)).isoformat(),
        }, client=client)

    def test_login_dashboard_session_and_security_headers(self):
        self.assertEqual(self.client.get("/login").status_code, 200)
        self.login()
        with self.client.session_transaction() as session:
            self.assertTrue(session.permanent)
        response = self.client.get("/dashboard")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Catalogue titles", response.data)
        self.assertEqual(response.headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        self.assertIn("Content-Security-Policy", response.headers)
        self.assertEqual(self.client.get("/health").json, {"status": "ok"})

    def test_invalid_login_is_rejected_and_throttled(self):
        for attempt in range(5):
            response = self.post(
                "/login", {"username": "admin", "password": "incorrect-password"}
            )
        self.assertEqual(response.status_code, 429)
        locked = self.post(
            "/login", {"username": "admin", "password": "correct-horse-battery-staple"}
        )
        self.assertEqual(locked.status_code, 429)

    def test_csrf_is_required(self):
        self.login()
        response = self.client.post("/books/new", data={"title": "No token"})
        self.assertEqual(response.status_code, 400)

    def test_catalogue_member_circulation_and_partial_fine_payments(self):
        self.login()
        book_id = self.create_book()
        member_id = self.create_member()
        self.issue(book_id, member_id)
        with self.app.app_context():
            db = get_db()
            loan = db.execute("SELECT * FROM loans ORDER BY id DESC LIMIT 1").fetchone()
            loan_id = loan["id"]
            db.execute(
                "UPDATE loans SET due_date=? WHERE id=?",
                ((date.today() - timedelta(days=3)).isoformat(), loan_id),
            )
            db.commit()

        self.post(f"/loans/{loan_id}/return")
        with self.app.app_context():
            db = get_db()
            returned = db.execute("SELECT status FROM loans WHERE id=?", (loan_id,)).fetchone()
            fine = db.execute("SELECT * FROM fines WHERE loan_id=?", (loan_id,)).fetchone()
            self.assertEqual(returned["status"], "returned")
            self.assertIsNotNone(fine)
            self.assertEqual(fine["amount"], 30.0)
            self.assertEqual(
                db.execute("SELECT available_copies FROM books WHERE id=?", (book_id,)).fetchone()[0],
                1,
            )
            fine_id = fine["id"]

        self.assertEqual(self.client.get(f"/fines/{fine_id}/pay").status_code, 200)
        self.post(f"/fines/{fine_id}/pay", {
            "amount": "12.50", "method": "cash", "reference": "RCPT-001"
        })
        with self.app.app_context():
            db = get_db()
            fine = db.execute("SELECT * FROM fines WHERE id=?", (fine_id,)).fetchone()
            self.assertEqual(fine["status"], "partial")
            self.assertEqual(fine["paid_amount"], 12.5)
            self.assertAlmostEqual(fine["amount"] - fine["paid_amount"], 17.5, places=2)

        self.post(f"/fines/{fine_id}/pay", {
            "amount": "17.50", "method": "bank_transfer", "reference": "TX-002"
        })
        with self.app.app_context():
            db = get_db()
            fine = db.execute("SELECT * FROM fines WHERE id=?", (fine_id,)).fetchone()
            payments = db.execute(
                "SELECT COUNT(*) FROM fine_payments WHERE fine_id=?", (fine_id,)
            ).fetchone()[0]
            self.assertEqual(fine["status"], "paid")
            self.assertEqual(fine["paid_amount"], 30.0)
            self.assertEqual(payments, 2)

    def test_issue_respects_member_loan_limit_and_book_inventory(self):
        self.login()
        with self.app.app_context():
            set_setting("max_active_loans_per_member", "1")
            get_db().commit()
        first_book = self.create_book("First title", copies=2)
        second_book = self.create_book("Second title", copies=2)
        member_id = self.create_member()
        self.issue(first_book, member_id)
        response = self.issue(second_book, member_id)
        self.assertIn(b"reached the borrowing limit", response.data)
        with self.app.app_context():
            db = get_db()
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM loans WHERE member_id=? AND status='active'", (member_id,)).fetchone()[0],
                1,
            )
            self.assertEqual(
                db.execute("SELECT available_copies FROM books WHERE id=?", (second_book,)).fetchone()[0],
                2,
            )

    def test_loan_renewal_limit_and_overdue_renewal_block(self):
        self.login()
        with self.app.app_context():
            set_setting("max_renewals", "1")
            get_db().commit()
        book_id = self.create_book()
        member_id = self.create_member()
        self.issue(book_id, member_id)
        with self.app.app_context():
            db = get_db()
            loan = db.execute("SELECT * FROM loans ORDER BY id DESC LIMIT 1").fetchone()
            loan_id = loan["id"]
            original_due = date.fromisoformat(loan["due_date"])
        self.post(f"/loans/{loan_id}/renew")
        with self.app.app_context():
            renewed = get_db().execute(
                "SELECT due_date, renewal_count FROM loans WHERE id=?", (loan_id,)
            ).fetchone()
            self.assertEqual(renewed["renewal_count"], 1)
            self.assertEqual(date.fromisoformat(renewed["due_date"]), original_due + timedelta(days=14))
        second = self.post(f"/loans/{loan_id}/renew")
        self.assertIn(b"renewal limit", second.data)
        with self.app.app_context():
            db = get_db()
            db.execute(
                "UPDATE loans SET due_date=? WHERE id=?",
                ((date.today() - timedelta(days=1)).isoformat(), loan_id),
            )
            db.commit()
        overdue = self.post(f"/loans/{loan_id}/renew")
        self.assertIn(b"must be returned before renewal", overdue.data)

    def test_librarian_cannot_open_admin_pages(self):
        with self.app.app_context():
            self.add_user("librarian", "a-secure-test-password", "librarian")
        self.login("librarian", "a-secure-test-password")
        response = self.client.get("/users", follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/dashboard", response.headers["Location"])

    def test_last_active_admin_cannot_deactivate_self(self):
        self.login()
        response = self.post("/users/1/deactivate")
        self.assertIn(b"cannot deactivate the account you are currently using", response.data)
        with self.app.app_context():
            user = get_db().execute("SELECT active, role FROM users WHERE id=1").fetchone()
            self.assertEqual(user["active"], 1)
            self.assertEqual(user["role"], "admin")

    def test_backup_restore_validates_and_preserves_recovery_copy(self):
        self.login()
        self.create_book("Snapshot title")
        self.post("/backups")
        backups = [name for name in os.listdir(self.backup_dir) if name.startswith("librarypro-") and name.endswith(".sqlite3")]
        self.assertEqual(len(backups), 1)
        backup_name = backups[0]
        self.create_book("Post-backup title")
        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT COUNT(*) FROM books").fetchone()[0], 2)
        self.post(f"/backups/{backup_name}/restore")
        with self.app.app_context():
            db = get_db()
            titles = [row[0] for row in db.execute("SELECT title FROM books ORDER BY title").fetchall()]
            self.assertEqual(titles, ["Snapshot title"])
        recovery = [name for name in os.listdir(self.backup_dir) if name.startswith("librarypro-pre-restore-")]
        self.assertEqual(len(recovery), 1)

    def test_corrupt_backup_is_rejected_without_replacing_database(self):
        self.login()
        book_id = self.create_book("Keep this record")
        bad_name = "librarypro-corrupt.sqlite3"
        with open(os.path.join(self.backup_dir, bad_name), "wb") as file:
            file.write(b"not a sqlite database")
        response = self.post(f"/backups/{bad_name}/restore")
        self.assertIn(b"Restore was cancelled", response.data)
        with self.app.app_context():
            self.assertIsNotNone(get_db().execute("SELECT id FROM books WHERE id=?", (book_id,)).fetchone())

    def test_csv_export_neutralises_formula_cells_and_audit_is_visible_to_admin(self):
        self.login()
        book_id = self.create_book("Export title")
        self.create_member(code="MEM-CSV", name="=HYPERLINK(1)")
        self.issue(book_id, 1)
        response = self.client.get("/reports/export.csv")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"'=HYPERLINK", response.data)
        audit = self.client.get("/audit")
        self.assertEqual(audit.status_code, 200)
        self.assertIn(b"loan.issued", audit.data)

    def test_member_inactive_account_cannot_borrow(self):
        self.login()
        book_id = self.create_book()
        member_id = self.create_member()
        with self.app.app_context():
            get_db().execute("UPDATE members SET status='inactive' WHERE id=?", (member_id,))
            get_db().commit()
        response = self.issue(book_id, member_id)
        self.assertIn(b"Choose an active member", response.data)
        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT COUNT(*) FROM loans").fetchone()[0], 0)


    def test_simultaneous_issue_cannot_double_borrow_last_copy(self):
        self.login()
        book_id = self.create_book("Only copy", copies=1)
        member_a = self.create_member("MEM-A", "Member A")
        member_b = self.create_member("MEM-B", "Member B")
        clients = [self.app.test_client(), self.app.test_client()]
        self.login(client=clients[0])
        self.login(client=clients[1])

        def attempt(client, member_id):
            token = "parallel-csrf-token"
            with client.session_transaction() as session:
                session["csrf_token"] = token
            return client.post("/loans/new", data={
                "book_id": str(book_id),
                "member_id": str(member_id),
                "due_date": (date.today() + timedelta(days=7)).isoformat(),
                "csrf_token": token,
            }, follow_redirects=True)

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(
                lambda pair: attempt(pair[0], pair[1]),
                [(clients[0], member_a), (clients[1], member_b)],
            ))
        self.assertTrue(all(response.status_code == 200 for response in results))
        with self.app.app_context():
            db = get_db()
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM loans WHERE book_id=? AND status='active'", (book_id,)).fetchone()[0],
                1,
            )
            self.assertEqual(
                db.execute("SELECT available_copies FROM books WHERE id=?", (book_id,)).fetchone()[0],
                0,
            )


    def test_account_password_can_be_changed_and_old_password_stops_working(self):
        self.login()
        changed = self.post("/account/password", {
            "current_password": "correct-horse-battery-staple",
            "new_password": "a-new-long-secure-password-2026",
            "confirm_password": "a-new-long-secure-password-2026",
        })
        self.assertIn(b"password has been changed", changed.data)
        with self.client.session_transaction() as session:
            self.assertTrue(session.permanent)
        self.post("/logout")
        old_login = self.post("/login", {
            "username": "admin", "password": "correct-horse-battery-staple"
        })
        self.assertIn(b"was not recognised", old_login.data)
        self.login(password="a-new-long-secure-password-2026")

    def test_member_borrowing_history_is_available(self):
        self.login()
        book_id = self.create_book("History title")
        member_id = self.create_member()
        self.issue(book_id, member_id)
        response = self.client.get(f"/members/{member_id}/history")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"History title", response.data)
        self.assertIn(b"MEM-001", response.data)


    def test_existing_database_is_migrated_without_losing_loan_records(self):
        old_path = os.path.join(self.temp_dir.name, "legacy.sqlite3")
        connection = sqlite3.connect(old_path)
        connection.executescript("""
            CREATE TABLE users (
                id INTEGER PRIMARY KEY, username TEXT, password_hash TEXT,
                role TEXT, active INTEGER, created_at TEXT
            );
            CREATE TABLE books (
                id INTEGER PRIMARY KEY, isbn TEXT, title TEXT, author TEXT,
                publisher TEXT, category TEXT, published_year INTEGER,
                shelf_location TEXT, total_copies INTEGER, available_copies INTEGER,
                created_at TEXT
            );
            CREATE TABLE members (
                id INTEGER PRIMARY KEY, member_code TEXT, full_name TEXT,
                email TEXT, phone TEXT, address TEXT, joined_on TEXT, status TEXT
            );
            CREATE TABLE loans (
                id INTEGER PRIMARY KEY, book_id INTEGER, member_id INTEGER,
                issued_by INTEGER, issue_date TEXT, due_date TEXT, return_date TEXT,
                status TEXT, created_at TEXT
            );
            CREATE TABLE fines (
                id INTEGER PRIMARY KEY, loan_id INTEGER, member_id INTEGER,
                amount REAL, paid_amount REAL, status TEXT, created_at TEXT, paid_at TEXT
            );
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE audit_log (
                id INTEGER PRIMARY KEY, user_id INTEGER, action TEXT,
                details TEXT, created_at TEXT
            );
            INSERT INTO loans (id, book_id, member_id, issue_date, due_date, status, created_at)
            VALUES (91, 1, 1, '2026-01-01', '2026-01-15', 'returned', '2026-01-01');
        """)
        connection.commit()
        connection.close()

        migrated = create_app({
            "TESTING": True,
            "SECRET_KEY": "migration-test-secret",
            "DATABASE": old_path,
            "BACKUP_DIR": os.path.join(self.temp_dir.name, "migration-backups"),
            "WTF_CSRF_ENABLED": True,
        })
        with migrated.app_context():
            db = get_db()
            columns = {row["name"] for row in db.execute("PRAGMA table_info(loans)").fetchall()}
            tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            original_loan = db.execute("SELECT id, renewal_count FROM loans WHERE id=91").fetchone()
            version = db.execute("PRAGMA user_version").fetchone()[0]
            self.assertIn("renewal_count", columns)
            self.assertIn("fine_payments", tables)
            self.assertIn("login_attempts", tables)
            self.assertEqual(original_loan["id"], 91)
            self.assertEqual(original_loan["renewal_count"], 0)
            self.assertEqual(version, 2)


if __name__ == "__main__":
    unittest.main()
