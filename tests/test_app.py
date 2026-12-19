import os
import tempfile
import unittest
from datetime import date, timedelta

from werkzeug.security import generate_password_hash

from librarypro import create_app
from librarypro.db import get_db


class LibraryProTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-secret-key",
            "DATABASE": os.path.join(self.temp_dir.name, "test.sqlite3"),
            "BACKUP_DIR": os.path.join(self.temp_dir.name, "backups"),
            "WTF_CSRF_ENABLED": True,
        })
        self.client = self.app.test_client()
        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO users (username, password_hash, role, active) VALUES (?, ?, ?, 1)",
                ("admin", generate_password_hash("correct-horse-battery-staple"), "admin"),
            )
            db.commit()

    def tearDown(self):
        self.temp_dir.cleanup()

    def set_csrf(self):
        with self.client.session_transaction() as session:
            session["csrf_token"] = "test-csrf-token"

    def post(self, path, data=None):
        self.set_csrf()
        payload = dict(data or {})
        payload["csrf_token"] = "test-csrf-token"
        return self.client.post(path, data=payload, follow_redirects=True)

    def login(self, username="admin", password="correct-horse-battery-staple"):
        response = self.post("/login", {"username": username, "password": password})
        self.assertEqual(response.status_code, 200)
        with self.client.session_transaction() as session:
            self.assertIn("user_id", session)

    def create_book_and_member(self):
        self.post("/books/new", {
            "title": "The Test Book", "author": "A. Writer", "isbn": "9780000000001",
            "publisher": "Test Press", "category": "Fiction", "published_year": "2020",
            "shelf_location": "A-01", "total_copies": "1",
        })
        self.post("/members/new", {
            "member_code": "MEM-001", "full_name": "Test Member",
            "email": "member@example.test", "phone": "0000000000",
            "address": "Library Street", "status": "active",
        })

    def test_login_dashboard_and_security_headers(self):
        self.assertEqual(self.client.get("/login").status_code, 200)
        self.login()
        response = self.client.get("/dashboard")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Catalogue titles", response.data)
        self.assertEqual(response.headers.get("X-Frame-Options"), "DENY")
        self.assertIn("Content-Security-Policy", response.headers)

    def test_invalid_login_is_rejected(self):
        response = self.post("/login", {"username": "admin", "password": "wrong-password"})
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"was not recognised", response.data)

    def test_csrf_is_required(self):
        self.login()
        response = self.client.post("/books/new", data={"title": "No token"})
        self.assertEqual(response.status_code, 400)

    def test_catalogue_member_circulation_and_fine_payment(self):
        self.login()
        self.create_book_and_member()
        with self.app.app_context():
            db = get_db()
            book_id = db.execute("SELECT id FROM books WHERE title='The Test Book'").fetchone()["id"]
            member_id = db.execute("SELECT id FROM members WHERE member_code='MEM-001'").fetchone()["id"]
            self.assertEqual(db.execute("SELECT available_copies FROM books WHERE id=?", (book_id,)).fetchone()[0], 1)
        due = (date.today() + timedelta(days=7)).isoformat()
        self.post("/loans/new", {"book_id": str(book_id), "member_id": str(member_id), "due_date": due})
        with self.app.app_context():
            db = get_db()
            loan_id = db.execute("SELECT id FROM loans ORDER BY id DESC LIMIT 1").fetchone()["id"]
            db.execute("UPDATE loans SET due_date=? WHERE id=?", ((date.today() - timedelta(days=3)).isoformat(), loan_id))
            db.commit()
        self.post(f"/loans/{loan_id}/return")
        with self.app.app_context():
            db = get_db()
            loan = db.execute("SELECT status FROM loans WHERE id=?", (loan_id,)).fetchone()
            fine = db.execute("SELECT id, amount FROM fines WHERE loan_id=?", (loan_id,)).fetchone()
            self.assertEqual(loan["status"], "returned")
            self.assertIsNotNone(fine)
            self.assertEqual(fine["amount"], 30.0)
            self.assertEqual(db.execute("SELECT available_copies FROM books WHERE id=?", (book_id,)).fetchone()[0], 1)
            fine_id = fine["id"]
        self.post(f"/fines/{fine_id}/pay")
        with self.app.app_context():
            paid = get_db().execute("SELECT status, paid_amount FROM fines WHERE id=?", (fine_id,)).fetchone()
            self.assertEqual(paid["status"], "paid")
            self.assertEqual(paid["paid_amount"], 30.0)

    def test_librarian_cannot_open_admin_pages(self):
        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO users (username, password_hash, role, active) VALUES (?, ?, ?, 1)",
                ("librarian", generate_password_hash("a-secure-test-password"), "librarian"),
            )
            db.commit()
        self.login("librarian", "a-secure-test-password")
        response = self.client.get("/users", follow_redirects=False)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/dashboard", response.headers["Location"])

    def test_csv_export_and_backup(self):
        self.login()
        self.create_book_and_member()
        self.post("/loans/new", {
            "book_id": "1", "member_id": "1",
            "due_date": (date.today() + timedelta(days=5)).isoformat(),
        })
        response = self.client.get("/reports/export.csv")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Loan ID,Book,Author", response.data)
        self.post("/backups")
        backup_dir = self.app.config["BACKUP_DIR"]
        self.assertTrue(any(name.endswith(".sqlite3") for name in os.listdir(backup_dir)))


if __name__ == "__main__":
    unittest.main()
