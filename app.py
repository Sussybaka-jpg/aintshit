import cgi
import html
import http.cookies
import json
import os
import random
import secrets
import smtplib
import sqlite3
from datetime import datetime
from email.message import EmailMessage
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, quote_plus, urlencode, urlparse
from urllib.request import Request, urlopen

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "app.db"
UPLOAD_DIR = BASE_DIR / "uploads"
STATIC_DIR = BASE_DIR / "static"
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "pdf"}
UPLOAD_DIR.mkdir(exist_ok=True)

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
SUPABASE_BUCKET = os.environ.get("SUPABASE_BUCKET", "exam-files")
SUPABASE_TABLE = os.environ.get("SUPABASE_FILES_TABLE", "exam_files")

sessions = {}


def init_db():
    db = sqlite3.connect(DB_PATH)
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('student','admin'))
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            original_name TEXT NOT NULL,
            storage_name TEXT NOT NULL,
            uploaded_by INTEGER NOT NULL,
            uploader_name TEXT NOT NULL,
            uploaded_at TEXT NOT NULL,
            FOREIGN KEY(uploaded_by) REFERENCES users(id)
        )
        """
    )
    exists = db.execute("SELECT id FROM users WHERE email='admin@example.com'").fetchone()
    if not exists:
        db.execute(
            "INSERT INTO users(username,email,password,role) VALUES(?,?,?,?)",
            ("admin", "admin@example.com", "admin123", "admin"),
        )
    db.commit()
    db.close()


def get_db():
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    return db


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def send_verification_email(to_email, code):
    smtp_host = os.environ.get("SMTP_HOST")
    smtp_port = os.environ.get("SMTP_PORT")
    smtp_user = os.environ.get("SMTP_USERNAME")
    smtp_pass = os.environ.get("SMTP_PASSWORD")
    smtp_sender = os.environ.get("SMTP_SENDER", smtp_user or "noreply@paperslol.local")

    if not (smtp_host and smtp_port and smtp_user and smtp_pass):
        print(f"SMTP is not configured. Verification code for {to_email}: {code}")
        return False

    msg = EmailMessage()
    msg["Subject"] = "Your 6-digit verification code"
    msg["From"] = smtp_sender
    msg["To"] = to_email
    msg.set_content(f"Your verification code is: {code}")

    with smtplib.SMTP(smtp_host, int(smtp_port)) as server:
        server.starttls()
        server.login(smtp_user, smtp_pass)
        server.send_message(msg)
    return True


def supabase_configured():
    return bool(SUPABASE_URL and SUPABASE_KEY)


def supabase_request(method, path, body=None, content_type="application/json", extra_headers=None):
    if not supabase_configured():
        raise RuntimeError("Supabase is not configured")

    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
    }
    if extra_headers:
        headers.update(extra_headers)

    payload = None
    if body is not None:
        if isinstance(body, (bytes, bytearray)):
            payload = body
        else:
            payload = json.dumps(body).encode("utf-8")
        if content_type:
            headers["Content-Type"] = content_type

    req = Request(f"{SUPABASE_URL}{path}", data=payload, method=method, headers=headers)
    try:
        with urlopen(req, timeout=30) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            if "application/json" in ctype and raw:
                return json.loads(raw.decode("utf-8"))
            return raw
    except HTTPError as e:
        detail = e.read().decode("utf-8", errors="ignore")
        raise RuntimeError(f"Supabase HTTP {e.code}: {detail or e.reason}") from e
    except URLError as e:
        raise RuntimeError(f"Supabase network error: {e}") from e


def list_files():
    if supabase_configured():
        params = urlencode({"select": "*", "order": "uploaded_at.desc"})
        rows = supabase_request("GET", f"/rest/v1/{SUPABASE_TABLE}?{params}")
        normalized = []
        for row in rows:
            normalized.append(
                {
                    "id": row.get("id"),
                    "original_name": row.get("original_name", ""),
                    "storage_name": row.get("storage_name", ""),
                    "username": row.get("uploader_name", "unknown"),
                    "uploaded_at": row.get("uploaded_at", datetime.utcnow().isoformat()),
                }
            )
        return normalized

    db = get_db()
    rows = db.execute(
        "SELECT files.*, users.username FROM files JOIN users ON users.id=files.uploaded_by ORDER BY files.uploaded_at DESC"
    ).fetchall()
    db.close()
    return [dict(r) for r in rows]


def get_file(file_id):
    if supabase_configured():
        params = urlencode({"select": "*", "id": f"eq.{file_id}", "limit": "1"})
        rows = supabase_request("GET", f"/rest/v1/{SUPABASE_TABLE}?{params}")
        if not rows:
            return None
        row = rows[0]
        return {
            "id": row.get("id"),
            "original_name": row.get("original_name", ""),
            "storage_name": row.get("storage_name", ""),
            "uploaded_at": row.get("uploaded_at", datetime.utcnow().isoformat()),
        }

    db = get_db()
    row = db.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
    db.close()
    return dict(row) if row else None


def create_file_record(original_name, storage_name, user_id, username):
    now = datetime.utcnow().isoformat()
    if supabase_configured():
        payload = {
            "original_name": original_name,
            "storage_name": storage_name,
            "uploaded_by": user_id,
            "uploader_name": username,
            "uploaded_at": now,
        }
        supabase_request("POST", f"/rest/v1/{SUPABASE_TABLE}", [payload], extra_headers={"Prefer": "return=minimal"})
        return

    db = get_db()
    db.execute(
        "INSERT INTO files(original_name,storage_name,uploaded_by,uploader_name,uploaded_at) VALUES(?,?,?,?,?)",
        (original_name, storage_name, user_id, username, now),
    )
    db.commit()
    db.close()


def upload_file(storage_name, content, original_name=""):
    if supabase_configured():
        ext = (original_name.rsplit(".", 1)[1].lower() if "." in original_name else "").strip()
        ctype = "application/pdf" if ext == "pdf" else "image/jpeg"
        if ext == "png":
            ctype = "image/png"
        path = f"/storage/v1/object/{quote(SUPABASE_BUCKET)}/{quote(storage_name)}"
        supabase_request("POST", path, content, content_type=ctype, extra_headers={"x-upsert": "true"})
        return

    (UPLOAD_DIR / storage_name).write_bytes(content)


def download_file_bytes(storage_name):
    if supabase_configured():
        path = f"/storage/v1/object/{quote(SUPABASE_BUCKET)}/{quote(storage_name)}"
        return supabase_request("GET", path)

    path = UPLOAD_DIR / storage_name
    if not path.exists():
        return None
    return path.read_bytes()


def delete_file(file_id, storage_name):
    if supabase_configured():
        storage_path = f"/storage/v1/object/{quote(SUPABASE_BUCKET)}/{quote(storage_name)}"
        supabase_request("DELETE", storage_path)
        params = urlencode({"id": f"eq.{file_id}"})
        supabase_request("DELETE", f"/rest/v1/{SUPABASE_TABLE}?{params}")
        return

    path = UPLOAD_DIR / storage_name
    if path.exists():
        path.unlink()
    db = get_db()
    db.execute("DELETE FROM files WHERE id=?", (file_id,))
    db.commit()
    db.close()


def page_shell(title, body, user=None, flash_msg=""):
    nav_auth = '<a href="/logout">Logout</a>' if user else '<a href="/login">Login</a>'
    flash_html = f'<div class="flash">{html.escape(flash_msg)}</div>' if flash_msg else ""
    storage_text = "Cloud Linked (Supabase)" if supabase_configured() else "Cloud Linked (Local Mode)"
    return f"""<!doctype html>
<html lang='en'>
<head>
  <meta charset='utf-8'>
  <meta name='viewport' content='width=device-width,initial-scale=1'>
  <title>{html.escape(title)} · paperslol</title>
  <link rel='stylesheet' href='/static/styles.css'>
</head>
<body>
  <header class='top-banner'>
    <div class='brand'>paperslol</div>
    <div class='credit'>MADE BY SPARSH RATHORE</div>
    <nav>
      <a href='/'>Home</a>
      <a href='/donation'>Donation</a>
      {nav_auth}
    </nav>
  </header>
  <main class='app-shell'>
    {flash_html}
    <div class='subtle'>Backend: {storage_text}</div>
    {body}
  </main>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    def get_session(self):
        cookies = http.cookies.SimpleCookie(self.headers.get("Cookie"))
        sid = cookies.get("sid").value if cookies.get("sid") else None
        if sid and sid in sessions:
            return sid, sessions[sid]
        sid = secrets.token_hex(16)
        sessions[sid] = {}
        return sid, sessions[sid]

    def send_html(self, content, status=200, sid=None):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        if sid:
            self.send_header("Set-Cookie", f"sid={sid}; Path=/; HttpOnly")
        self.end_headers()
        self.wfile.write(content.encode("utf-8"))

    def redirect(self, location, sid=None):
        self.send_response(303)
        self.send_header("Location", location)
        if sid:
            self.send_header("Set-Cookie", f"sid={sid}; Path=/; HttpOnly")
        self.end_headers()

    def current_user(self, sess):
        uid = sess.get("user_id")
        if not uid:
            return None
        db = get_db()
        user = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        db.close()
        return user

    def parse_post(self):
        ctype, pdict = cgi.parse_header(self.headers.get("Content-Type", ""))
        if ctype == "multipart/form-data":
            pdict["boundary"] = pdict["boundary"].encode("utf-8")
            return cgi.FieldStorage(fp=self.rfile, headers=self.headers, environ={"REQUEST_METHOD": "POST"})
        length = int(self.headers.get("Content-Length", 0))
        data = self.rfile.read(length).decode("utf-8")
        return parse_qs(data)

    def do_GET(self):
        sid, sess = self.get_session()
        parsed = urlparse(self.path)
        path = parsed.path
        flash = sess.pop("flash", "")
        user = self.current_user(sess)

        if path.startswith("/static/"):
            file_path = STATIC_DIR / path.replace("/static/", "")
            if file_path.exists() and file_path.is_file():
                self.send_response(200)
                self.send_header("Content-Type", "text/css")
                self.end_headers()
                self.wfile.write(file_path.read_bytes())
            else:
                self.send_error(404)
            return

        if path == "/":
            try:
                files = list_files()
            except RuntimeError as e:
                files = []
                flash = f"Error loading files: {e}"

            file_rows = "".join(
                f"<tr><td>{html.escape(str(f['original_name']))}</td>"
                f"<td>{html.escape(str(f['username']))}</td>"
                f"<td>{html.escape(datetime.fromisoformat(str(f['uploaded_at']).replace('Z','')).strftime('%d %b %Y, %I:%M %p'))}</td>"
                "<td>"
                + (f"<a class='inline-link' href='/download/{f['id']}'>Download</a>" if user else "<a class='inline-link' href='/login'>Login to Download</a>")
                + (
                    f" <form method='post' action='/delete/{f['id']}' class='inline'>"
                    "<button class='danger' type='submit'>Delete</button></form>"
                    if user and user["role"] == "admin"
                    else ""
                )
                + "</td></tr>"
                for f in files
            )

            upload_panel = ""
            floating_upload = "<a href='/login' class='fab-upload' aria-label='Login to upload'>+</a>"
            if user and user["role"] == "student":
                upload_panel = """
<section class='glass-card'>
  <h3>Upload Exam Material</h3>
  <p class='subtle'>Allowed files: JPG, PNG, PDF</p>
  <form method='post' action='/upload' enctype='multipart/form-data'>
    <input type='file' name='exam_file' accept='.jpg,.jpeg,.png,.pdf' required>
    <button type='submit'>Upload to Cloud Vault</button>
  </form>
</section>
"""
                floating_upload = """
<form method='post' action='/upload' enctype='multipart/form-data' id='floating-upload-form'>
  <input type='file' id='floating-upload-input' name='exam_file' accept='.jpg,.jpeg,.png,.pdf' hidden required>
  <button type='button' class='fab-upload' id='fab-upload-btn' aria-label='Upload file'>+</button>
</form>
<script>
  const uploadBtn = document.getElementById('fab-upload-btn');
  const uploadInput = document.getElementById('floating-upload-input');
  const uploadForm = document.getElementById('floating-upload-form');
  if (uploadBtn && uploadInput && uploadForm) {
    uploadBtn.addEventListener('click', () => uploadInput.click());
    uploadInput.addEventListener('change', () => {
      if (uploadInput.files.length > 0) {
        uploadForm.submit();
      }
    });
  }
</script>
"""

            body = f"""
<div class='dashboard-grid'>
  <aside class='sidebar'>
    <div class='logo'>
      <div class='logo-icon'>🔒</div>
      <div>
        <div class='logo-title'>paperslol</div>
        <div class='subtle'>Secure Academic Cloud</div>
      </div>
    </div>
    <a class='menu active' href='/'>Home</a>
    <a class='menu' href='/donation'>Donations</a>
    <div class='broadcast'>
      <h4>Broadcast</h4>
      <p>For adervisment dm me on insta</p>
      <strong>DM @FIRE.DRGON</strong>
    </div>
  </aside>

  <section class='content-area'>
    <div class='hero'>
      <h2>Welcome to your Exam Vault</h2>
      <p>Store exam sheets safely and access them anytime.</p>
      <div class='status'>Cloud Linked</div>
    </div>

    <section class='glass-card ad-card'>
      <h3>Advertisement</h3>
      <p>For adervisment DM me on insta</p>
    </section>

    {upload_panel}

    <section class='glass-card'>
      <h3>Available Files</h3>
      <table>
        <thead><tr><th>File</th><th>Uploaded By</th><th>Uploaded At</th><th>Actions</th></tr></thead>
        <tbody>{file_rows or '<tr><td colspan="4">No files uploaded yet.</td></tr>'}</tbody>
      </table>
    </section>
    {floating_upload}
  </section>
</div>
"""
            self.send_html(page_shell("Home", body, user, flash), sid=sid)
            return

        if path == "/login":
            body = """
<div class='auth-wrap'>
  <section class='auth-card'>
    <div class='auth-top'>
      <div class='logo-icon big'>🔐</div>
      <h2>paperslol</h2>
      <p>Secure Academic Cloud</p>
    </div>

    <div class='tabline'>
      <button type='button' class='tab active' data-target='student-pane'>Student</button>
      <button type='button' class='tab' data-target='admin-pane'>Admin</button>
    </div>

    <div id='student-pane' class='pane active'>
      <form method='post' action='/login'>
        <input type='hidden' name='role' value='student'>
        <label>Username</label>
        <input name='username' placeholder='e.g. sparsh_rathore' required>
        <label>Cloud Email</label>
        <input type='email' name='email' placeholder='name@college.edu' required>
        <p class='helper'>
          <a href='/verify-email' target='_blank' rel='noopener noreferrer'>Continue with email verification in new tab</a>
        </p>
        <label>6-Digit Code</label>
        <input name='verification_code' maxlength='6' placeholder='000000' required>
        <label>Password</label>
        <input type='password' name='password' required>
        <button type='submit'>Login as Student</button>
      </form>
    </div>

    <div id='admin-pane' class='pane'>
      <form method='post' action='/login'>
        <input type='hidden' name='role' value='admin'>
        <label>Admin Email</label>
        <input type='email' name='email' value='admin@example.com' required>
        <label>Password</label>
        <input type='password' name='password' value='admin123' required>
        <button type='submit'>Login as Admin</button>
      </form>
    </div>
  </section>
</div>
<script>
  const tabs = document.querySelectorAll('.tab');
  const panes = document.querySelectorAll('.pane');
  tabs.forEach(tab => {
    tab.addEventListener('click', () => {
      tabs.forEach(t => t.classList.remove('active'));
      panes.forEach(p => p.classList.remove('active'));
      tab.classList.add('active');
      document.getElementById(tab.dataset.target).classList.add('active');
    });
  });
</script>
"""
            self.send_html(page_shell("Login", body, user, flash), sid=sid)
            return

        if path == "/verify-email":
            q = parse_qs(parsed.query)
            email = q.get("email", [""])[0]
            preview = sess.get("code_preview", "")
            preview_html = (
                f"<p class='note'>Dev preview code for {html.escape(email or sess.get('verification_email', ''))}:"
                f" <code>{html.escape(preview)}</code></p>"
                if preview
                else ""
            )
            body = f"""
<div class='auth-wrap'>
  <section class='auth-card slim'>
    <h2>Verify Cloud Email</h2>
    <p>Enter your email to receive a 6-digit verification code.</p>
    <form method='post' action='/verify-email'>
      <label>Email</label>
      <input type='email' name='email' value='{html.escape(email)}' required>
      <button type='submit'>Send Verification Code</button>
    </form>
    {preview_html}
  </section>
</div>
"""
            self.send_html(page_shell("Verify Email", body, user, flash), sid=sid)
            return

        if path == "/donation":
            body = """
<div class='auth-wrap'>
  <section class='auth-card slim'>
    <h2>Donation</h2>
    <p>Follow me on insta fire.drgon</p>
  </section>
</div>
"""
            self.send_html(page_shell("Donation", body, user, flash), sid=sid)
            return

        if path.startswith("/download/"):
            if not user:
                sess["flash"] = "Please log in first."
                self.redirect("/login", sid=sid)
                return

            file_id = int(path.split("/")[-1])
            row = get_file(file_id)
            if not row:
                sess["flash"] = "File not found"
                self.redirect("/", sid=sid)
                return

            try:
                content = download_file_bytes(row["storage_name"])
            except RuntimeError as e:
                sess["flash"] = f"Download failed: {e}"
                self.redirect("/", sid=sid)
                return
            if not content:
                sess["flash"] = "File missing on server"
                self.redirect("/", sid=sid)
                return

            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", f"attachment; filename=\"{row['original_name']}\"")
            self.end_headers()
            self.wfile.write(content)
            return

        if path == "/logout":
            sess.clear()
            sess["flash"] = "Logged out"
            self.redirect("/", sid=sid)
            return

        self.send_error(404)

    def do_POST(self):
        sid, sess = self.get_session()
        path = urlparse(self.path).path
        user = self.current_user(sess)

        if path == "/verify-email":
            data = self.parse_post()
            email = (data.get("email", [""])[0] if isinstance(data, dict) else data.getvalue("email", "")).strip().lower()
            if not email:
                sess["flash"] = "Email is required"
                self.redirect("/verify-email", sid=sid)
                return
            code = f"{random.randint(0, 999999):06d}"
            sess["verification_email"] = email
            sess["verification_code"] = code
            sent = send_verification_email(email, code)
            sess["code_preview"] = code
            sess["flash"] = "Verification code sent to email." if sent else "Verification code generated (SMTP not configured)."
            self.redirect(f"/verify-email?email={quote_plus(email)}", sid=sid)
            return

        if path == "/login":
            data = self.parse_post()
            getv = (lambda k: data.get(k, [""])[0]) if isinstance(data, dict) else (lambda k: data.getvalue(k, ""))
            role = getv("role")
            username = getv("username").strip()
            email = getv("email").strip().lower()
            password = getv("password")
            db = get_db()
            user_row = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()

            if role == "student":
                code = getv("verification_code").strip()
                if sess.get("verification_email") != email or sess.get("verification_code") != code:
                    db.close()
                    sess["flash"] = "Please verify email with the 6-digit code first."
                    self.redirect("/login", sid=sid)
                    return
                if user_row is None:
                    db.execute(
                        "INSERT INTO users(username,email,password,role) VALUES(?,?,?,?)",
                        (username or email.split("@")[0], email, password, "student"),
                    )
                    db.commit()
                    user_row = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
                elif user_row["role"] != "student" or user_row["password"] != password:
                    db.close()
                    sess["flash"] = "Invalid student credentials"
                    self.redirect("/login", sid=sid)
                    return
            else:
                if user_row is None or user_row["role"] != "admin" or user_row["password"] != password:
                    db.close()
                    sess["flash"] = "Invalid admin credentials"
                    self.redirect("/login", sid=sid)
                    return

            sess["user_id"] = user_row["id"]
            db.close()
            sess["flash"] = "Logged in successfully"
            self.redirect("/", sid=sid)
            return

        if path == "/upload":
            if not user or user["role"] != "student":
                sess["flash"] = "Only students can upload"
                self.redirect("/", sid=sid)
                return
            fs = self.parse_post()
            fileitem = fs["exam_file"] if "exam_file" in fs else None
            if not fileitem or not getattr(fileitem, "filename", ""):
                sess["flash"] = "Choose a file"
                self.redirect("/", sid=sid)
                return
            filename = os.path.basename(fileitem.filename)
            if not allowed_file(filename):
                sess["flash"] = "Only JPG, PNG and PDF files are allowed"
                self.redirect("/", sid=sid)
                return

            storage_name = f"{datetime.utcnow().strftime('%Y%m%d%H%M%S%f')}_{filename}"
            content = fileitem.file.read()
            try:
                upload_file(storage_name, content, filename)
                create_file_record(filename, storage_name, user["id"], user["username"])
            except RuntimeError as e:
                sess["flash"] = f"Upload failed: {e}"
                self.redirect("/", sid=sid)
                return

            sess["flash"] = "File uploaded"
            self.redirect("/", sid=sid)
            return

        if path.startswith("/delete/"):
            if not user or user["role"] != "admin":
                sess["flash"] = "Only admin can delete"
                self.redirect("/", sid=sid)
                return

            file_id = int(path.split("/")[-1])
            row = get_file(file_id)
            if not row:
                sess["flash"] = "File not found"
                self.redirect("/", sid=sid)
                return

            try:
                delete_file(file_id, row["storage_name"])
            except RuntimeError as e:
                sess["flash"] = f"Delete failed: {e}"
                self.redirect("/", sid=sid)
                return

            sess["flash"] = "File deleted"
            self.redirect("/", sid=sid)
            return

        self.send_error(HTTPStatus.NOT_FOUND)


if __name__ == "__main__":
    init_db()
    server = ThreadingHTTPServer(("0.0.0.0", 5000), Handler)
    print("Server running at http://0.0.0.0:5000")
    server.serve_forever()
