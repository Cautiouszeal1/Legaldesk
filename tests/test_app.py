import base64
import hashlib
import hmac
import io
import json
import os
import secrets
import tempfile
import time
import unittest

from docx import Document
from pypdf import PdfReader
from reportlab.pdfgen import canvas
from werkzeug.security import generate_password_hash

from legaldesk import convert as cv
from legaldesk import create_app
from legaldesk.core import one, run, sanitize, totp_at


def make_pdf(pages=2, rotate=0):
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(600, 800))
    for i in range(pages):
        c.setFont("Helvetica", 18)
        c.drawString(60, 700, f"SECRETNAME page {i + 1}")
        c.drawString(60, 100, "Ordinary footer text")
        if rotate:
            c.setPageRotation(rotate)
        c.showPage()
    c.save()
    return buf.getvalue()


class AppTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        if os.environ.get("DATABASE_URL"):  # same tests against PostgreSQL
            from legaldesk import pg
            con = pg.Connection(os.environ["DATABASE_URL"])
            con.executescript("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
            con.close()
        self.app = create_app(self.tmp.name)
        self.app.testing = True

    def tearDown(self):
        self.tmp.cleanup()

    def client(self):
        c = self.app.test_client()
        c.get("/signup")
        with c.session_transaction() as s:
            c.token = s["csrf"]
        return c

    def post(self, c, url, data=None, **kw):
        with c.session_transaction() as s:
            token = s.get("csrf")
        if token is None:
            c.get("/login")
            with c.session_transaction() as s:
                token = s["csrf"]
        if "json" in kw:
            return c.post(url, headers={"X-CSRF": token}, **kw)
        return c.post(url, data={**(data or {}), "csrf": token}, **kw)

    def firm(self, email, active=True):
        c = self.client()
        self.post(c, "/signup", {"firm": email, "name": "A", "email": email,
                                 "password": secrets.token_urlsafe(12)})
        if active:
            with self.app.test_request_context():
                run("UPDATE firms SET paid_until=? WHERE id=(SELECT firm_id FROM users WHERE email=?)",
                    time.time() + 9999, email)
        return c

    def upload(self, c, data, name):
        r = self.post(c, "/upload", {"files": (io.BytesIO(data), name)}, content_type="multipart/form-data")
        return r.headers.get("Location", "")

    def test_payment_required_and_csrf(self):
        c = self.firm("a@x.test", active=False)
        self.assertIn("/billing", self.post(c, "/new-opinion", {"template": "Blank"}).location)
        self.assertEqual(c.post("/new-opinion", data={}).status_code, 400)

    def test_firms_cannot_see_each_other(self):
        a, b = self.firm("a@x.test"), self.firm("b@x.test")
        url = self.upload(a, make_pdf(), "case.pdf")
        self.assertRegex(url, r"/pdf/\d+")
        doc = url.rsplit("/", 1)[1]
        self.assertEqual(a.get(url).status_code, 200)
        for path in (url, f"{url}/file", f"/documents/{doc}/download/pdf", f"/documents/{doc}/history"):
            self.assertEqual(b.get(path).status_code, 404, path)
        self.assertEqual(self.post(b, f"/documents/{doc}/delete").status_code, 404)

    def test_disguised_file_rejected(self):
        c = self.firm("a@x.test")
        self.assertNotIn("/pdf/", self.upload(c, b"<script>alert(1)</script>", "evil.pdf"))

    def test_edit_redact_and_conflict(self):
        c = self.firm("a@x.test")
        url = self.upload(c, make_pdf(), "case.pdf")
        ops = {"base": 1, "pages": [{"src": 1, "rotate": 90}, {"src": 0}],
               "annots": {"0": [{"type": "redact", "x": 0.05, "y": 0.08, "w": 0.6, "h": 0.07}]},
               "watermark": "DRAFT", "bates": {"prefix": "AB-", "start": 7}}
        r = self.post(c, url + "/save", json=ops)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        out = PdfReader(io.BytesIO(c.get(url + "/file").data))
        texts = [p.extract_text() for p in out.pages]
        self.assertIn("SECRETNAME page 2", texts[0])
        self.assertNotIn("SECRETNAME", texts[1])
        self.assertIn("AB-000008", texts[1])
        self.assertEqual(out.pages[0].rotation, 90)
        self.assertEqual(self.post(c, url + "/save", json=ops).status_code, 409)

    def test_extract_and_bad_range(self):
        data = make_pdf(3)
        self.assertEqual(len(PdfReader(io.BytesIO(cv.extract_pages(data, "1,3"))).pages), 2)
        with self.assertRaises(cv.UserError):
            cv.extract_pages(data, "1-999999999")

    def test_marks_land_correctly_on_rotated_pages(self):
        import pypdfium2 as pdfium
        for rot in (0, 90, 180, 270):
            out = cv.edit_pdf(make_pdf(1, rot), {"annots": {"0": [
                {"type": "redact", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.1}]}}, [])
            im = pdfium.PdfDocument(out)[0].render(scale=1).to_pil().convert("L")
            self.assertLess(im.getpixel((int(im.width * 0.2), int(im.height * 0.15))), 30, rot)
            self.assertGreater(im.getpixel((int(im.width * 0.8), int(im.height * 0.55))), 225, rot)

    def test_opinion_save_export_compare_and_sanitise(self):
        c = self.firm("a@x.test")
        url = self.post(c, "/new-opinion", {"template": "Legal opinion"}).location
        doc = url.rsplit("/", 1)[1]
        body = ('<h1>Opinion</h1><p onclick="x()">The claim is <strong>strong</strong>.</p>'
                '<script>bad()</script><ol><li>First</li></ol><table><tbody><tr><td>Cell</td></tr></tbody></table>')
        self.assertEqual(self.post(c, url + "/save", json={"html": body, "base": 1}).status_code, 200)
        page = c.get(url).get_data(as_text=True)
        self.assertNotIn("onclick", page)
        self.assertNotIn("bad()", page)
        word = c.get(f"/documents/{doc}/download/docx").data
        self.assertIn("The claim is strong.", [p.text for p in Document(io.BytesIO(word)).paragraphs])
        self.assertTrue(c.get(f"/documents/{doc}/download/pdf").data.startswith(b"%PDF"))
        self.assertIn("<ins>", c.get(f"/documents/{doc}/history?a=1&b=2").get_data(as_text=True))
        again = cv.docx_to_html(word)
        for part in ("<h1>Opinion</h1>", "<strong>strong</strong>", "<li>First</li>", "<td>Cell</td>"):
            self.assertIn(part, again)
        self.assertEqual(self.post(c, "/upload", {"files": (io.BytesIO(word), "in.docx")},
                                   content_type="multipart/form-data").status_code, 302)

    def test_sanitiser(self):
        out = sanitize('<img src=x onerror=a()><a href="javascript:a()">t</a><p style="color:red">&lt;b&gt;</p>')
        self.assertEqual(out, "t<p>&lt;b&gt;</p>")

    def test_paystack_webhook(self):
        key = secrets.token_hex(16)
        os.environ["PAYSTACK_SECRET_KEY"] = key
        self.addCleanup(os.environ.pop, "PAYSTACK_SECRET_KEY")
        c = self.firm("a@x.test", active=False)
        with self.app.test_request_context():
            run("INSERT INTO payments(firm_id,reference,amount,currency,days,status,method,created)"
                " VALUES(1,'r1',500,'USD',30,'pending','paystack',0)")

        def send(amount, sig=None):
            raw = json.dumps({"event": "charge.success",
                              "data": {"reference": "r1", "amount": amount, "currency": "USD"}}).encode()
            return c.post("/webhooks/paystack", data=raw, headers={
                "X-Paystack-Signature": sig or hmac.new(key.encode(), raw, hashlib.sha512).hexdigest()})

        def paid_until():
            with self.app.test_request_context():
                return one("SELECT paid_until FROM firms WHERE id=1")[0]

        self.assertEqual(send(500, "forged").status_code, 401)
        send(100)
        self.assertEqual(paid_until(), 0)
        send(500)
        first = paid_until()
        self.assertGreater(first, time.time() + 29 * 86400)
        send(500)
        self.assertEqual(paid_until(), first)

    def test_admin_needs_password_and_code(self):
        pw, secret = secrets.token_urlsafe(16), base64.b32encode(secrets.token_bytes(20)).decode()
        with self.app.test_request_context():
            run("INSERT INTO admins(email,pw,totp) VALUES('o@x.test',?,?)", generate_password_hash(pw), secret)
        self.firm("a@x.test", active=False)
        c = self.client()
        self.assertEqual(c.get("/backoffice/").status_code, 302)
        form = {"email": "o@x.test", "password": pw, "code": "000000x"}
        self.post(c, "/backoffice/login", form)
        self.assertEqual(c.get("/backoffice/").status_code, 302)
        form["code"] = totp_at(secret, int(time.time() // 30))
        self.post(c, "/backoffice/login", form)
        self.assertEqual(c.get("/backoffice/").status_code, 200)
        self.post(c, "/backoffice/", {"action": "activate", "firm_id": "1", "paid": "1"})
        self.assertIn("USD 5.00", c.get("/backoffice/").get_data(as_text=True))
        other = self.client()
        self.post(other, "/backoffice/login", form)  # the same code cannot be reused
        self.assertEqual(other.get("/backoffice/").status_code, 302)

    def test_first_admin_enrolment(self):
        pw = secrets.token_urlsafe(16)
        os.environ.update(ADMIN_EMAIL="Boss@x.test", ADMIN_PASSWORD=pw)
        self.addCleanup(os.environ.pop, "ADMIN_EMAIL")
        self.addCleanup(os.environ.pop, "ADMIN_PASSWORD")
        c = self.client()
        r = self.post(c, "/backoffice/login", {"email": "boss@x.test", "password": pw, "code": "000000"})
        self.assertIn("/enrol", r.location)
        with c.session_transaction() as s:
            secret = s["enrol"][1]
        self.post(c, "/backoffice/enrol", {"code": totp_at(secret, int(time.time() // 30))})
        with self.app.test_request_context():
            self.assertEqual(one("SELECT COUNT(*) FROM admins")[0], 1)
        again = self.post(self.client(), "/backoffice/login", {"email": "boss@x.test", "password": pw, "code": "0"})
        self.assertEqual(again.status_code, 200)

    def test_search_and_team_pages(self):
        c = self.firm("a@x.test")
        self.upload(c, make_pdf(), "Okafor lease.pdf")
        self.assertIn("Okafor lease", c.get("/app?q=OKAFOR").get_data(as_text=True))
        self.assertIn("No documents yet", c.get("/app?q=zzz").get_data(as_text=True))
        self.assertEqual(c.get("/team").status_code, 200)
        self.assertEqual(c.get("/billing").status_code, 200)

    def test_expired_firm_can_still_download(self):
        c = self.firm("a@x.test")
        url = self.upload(c, make_pdf(), "case.pdf")
        doc = url.rsplit("/", 1)[1]
        with self.app.test_request_context():
            run("UPDATE firms SET paid_until=0")
        self.assertIn("/billing", c.get(url).location)
        self.assertEqual(c.get(f"/documents/{doc}/download/pdf").status_code, 200)


if __name__ == "__main__":
    unittest.main()
