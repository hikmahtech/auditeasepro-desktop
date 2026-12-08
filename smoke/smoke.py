"""The Windows smoke test's checks against the running app, over HTTP (windows/README.md).

smoke.ps1 installs and starts the app and calls one step at a time:

    python smoke.py <step> --port 8765 --state <file>

Steps keep what later steps need (the token, ids, the backup's name) in the state file. Each step
fails with a message and a non-zero exit. Standard library only: it runs on the app's own Python.

The licence keys come from the environment and are never printed: AEP_SMOKE_KEY, the free personal key
the app is set up with, and AEP_SMOKE_PRO_KEY, a Professional key pasted later (the `pro` step).

`fake-ai` serves a stand-in for an OpenAI-compatible AI server's chat. It lets the smoke turn AI on
(which restarts the app) without any AI service. Search by meaning runs on the local embedding model
installed with the app (no embed_model is named), as it does for a person: the .docx is read through
the document reader and found by its words.
"""

import argparse
import hashlib
import io
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

EMAIL = "smoke@auditeasepro.com"  # the address the smoke licence key was made for
PASSWORD = "Smoke-test-only-" + "x7Q2pL9v"  # a throwaway install on a throwaway runner
PHRASE = "petty cash reconciliation for the smoke check"
AUDIT = "Smoke audit"
AFTER_BACKUP = "Smoke audit after backup"
AUDIT_PRO = "Smoke audit on Professional"


class Failed(Exception):
    pass


class App:
    def __init__(self, port, state_file):
        self.base = f"http://127.0.0.1:{port}"
        self.state_file = Path(state_file)
        try:
            self.state = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.state = {}

    def save(self, **values):
        self.state.update(values)
        self.state_file.write_text(json.dumps(self.state), encoding="utf-8")

    def call(self, method, path, body=None, headers=None, raw=None, content_type=None, expect=(200, 201, 202)):
        """(status, parsed JSON or bytes). Fails on an unexpected status, with the answer's text."""
        sent = {"Accept": "application/json", **(headers or {})}
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            sent["Content-Type"] = "application/json"
        if content_type:
            sent["Content-Type"] = content_type
        if self.state.get("access") and "Authorization" not in sent:
            sent["Authorization"] = f"Bearer {self.state['access']}"
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=sent)
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                status, content, kind = response.status, response.read(), response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as error:
            status, content, kind = error.code, error.read(), error.headers.get("Content-Type", "")
        if status not in expect:
            raise Failed(f"{method} {path}: {status} {content[:500].decode('utf-8', 'replace')}")
        if "json" in kind:
            return status, json.loads(content or b"null")
        return status, content

    def wait(self, what, check, timeout=300, every=2):
        deadline = time.monotonic() + timeout
        while True:
            found = check()
            if found:
                return found
            if time.monotonic() > deadline:
                raise Failed(f"timed out after {timeout}s waiting for {what}")
            time.sleep(every)


def ok(message):
    print(f"ok: {message}", flush=True)


# ---- the steps ----


def setup(app, args):
    key = os.environ.get("AEP_SMOKE_KEY", "").strip()
    if not key:
        raise Failed("AEP_SMOKE_KEY is not set")
    _, status = app.call("GET", "/api/desktop/status")
    if not (status["desktop"] and status["needs_key"] and status["needs_account"]):
        raise Failed(f"a fresh install should ask for a key and an account: {status}")
    body = {"key": key, "name": "Smoke Tester", "email": EMAIL, "password": PASSWORD}
    app.call("POST", "/api/desktop/setup", body=body, headers={"Origin": app.base}, expect=(201,))
    _, status = app.call("GET", "/api/desktop/status")
    if status["needs_key"] or status["needs_account"]:
        raise Failed(f"still not set up: {status}")
    ok("set up with the licence key, a name, an email and a password")


def signin(app, args):
    app.state.pop("access", None)
    _, tokens = app.call("POST", "/api/token/", body={"email": EMAIL, "password": PASSWORD})
    app.save(access=tokens["access"])
    ok("signed in")


def audit(app, args):
    unique = uuid.uuid4().hex[:6]
    _, owner = app.call(
        "POST",
        "/api/system/users/",
        body={"email": f"owner-{unique}@example.com", "first_name": "Owner", "last_name": "Person", "is_active": False},
    )
    app.call("POST", "/api/system/org-units/", body={"name": "Finance", "head_id": owner["id"]})
    _, holders = app.call("GET", "/api/audit_universe/admin-business-stakeholders/")
    holders = holders.get("results", holders) if isinstance(holders, dict) else holders
    holder = next((h for h in holders if h.get("user_id") == owner["id"]), None)
    if holder is None:
        raise Failed(f"no stakeholder row for the business owner: {holders}")
    _, entity = app.call(
        "POST",
        "/api/audit_universe/audit-entities/",
        body={"name": "Smoke Entity", "description": "Made by the smoke test", "key_stakeholder_id": holder["id"]},
    )
    made = make_audit(app, AUDIT, entity["id"])
    app.save(audit_id=made, entity_id=entity["id"])
    if not audits_named(app, AUDIT):
        raise Failed("the new audit is not in the list")
    ok(f"made audit {made}")


def make_audit(app, name, entity):
    body = {
        "name": name,
        "audit_entity_id": entity,
        "auditors_id": [],
        "business_users_id": [],
        "preparer_id": None,
        "reviewer_id": None,
        "assign_to_id": None,
        "qa_id": None,
    }
    return app.call("POST", "/api/audit_engagement/audit/", body=body)[1]["id"]


def audits_named(app, name):
    _, found = app.call("GET", "/api/audit_engagement/audit/user/?name=" + urllib.parse.quote(name))
    found = found.get("results", found) if isinstance(found, dict) else found
    return [row for row in found if row.get("name") == name]


def run_report(app, path, audit=None):
    """Start a report job on the worker (path: draftreport or report) and wait for it."""
    _, job = app.call("POST", f"/api/audit_engagement/audit/{audit or app.state['audit_id']}/{path}", body={})

    def finished():
        _, now = app.call("GET", f"/api/audit_engagement/report-jobs/{job['job_id']}/")
        if now["status"] == "failed":
            raise Failed(f"the report job failed: {now.get('error')}")
        return now if now["status"] == "done" else None

    app.wait("the report job on the worker", finished, timeout=600)
    ok(f"the worker ran the {path} job")


def report_file(app, view, kind, audit=None):
    """The audit's report file (view: pdf or word; kind: draft_report_file or report_file), or None."""
    query = urllib.parse.urlencode({"audit_id": audit or app.state["audit_id"], "view": view, "type": kind})
    _, files = app.call("GET", f"/api/audit_engagement/audit/report_file/?{query}")
    files = files.get("results", files) if isinstance(files, dict) else files
    document = files[0]["document"] if files else None
    return app.call("GET", f"/api/system/documents/{document['id']}/view/")[1] if document else None


def page_licence(app):
    """The licence as the app writes it into its page (<script id="licence">, auditeasepro_be/urls.py):
    plan, endsAt, state. The key itself is never in it."""
    _, page = app.call("GET", "/", headers={"Accept": "text/html"})
    found = re.search(rb'<script[^>]*\bid="licence"[^>]*>(.*?)</script>', page, re.S)
    if not found:
        raise Failed("the page carries no licence")
    return json.loads(found[1])


def pdf_text(content):
    """A PDF's text, with no whitespace: WeasyPrint may place words apart without a space between them.
    Read with the app's own pypdfium2."""
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument(content)
    return re.sub(r"\s+", "", "".join(page.get_textpage().get_text_range() for page in document))


# what a report made on the free personal key says at the foot of every page (audit_engagement/reports.py)
PERSONAL_LINES = ("not for commercial use", f"Licensed to {EMAIL}")


def publish(app, audit):
    """Sign off and publish the audit's final report; its PDF's text (pdf_text)."""
    app.call("POST", f"/api/audit_engagement/audit/{audit}/signoff/", body={"comment": "smoke"})
    run_report(app, "report", audit)
    content = report_file(app, "pdf", "report_file", audit)
    if not content or not content.startswith(b"%PDF"):
        raise Failed(f"the final report is not a PDF: {(content or b'')[:20]!r}")
    return pdf_text(content)


def word_copy(app, audit, name, licence):
    """Open the final report's Word copy as Word would, a zip holding word/document.xml naming the audit."""
    content = report_file(app, "word", "report_file", audit)
    if content is None:
        raise Failed(f"the {licence} licence made no Word copy of the final report")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            body = archive.read("word/document.xml").decode("utf-8")
    except (zipfile.BadZipFile, KeyError) as error:
        raise Failed(f"the final report's .docx does not open: {error}")
    if name not in body:
        raise Failed(f"the final report's .docx does not name the audit {name!r}")
    ok(f"{licence} licence: the final report's .docx opens ({len(content)} bytes) and names the audit")


def pdf(app, args):
    run_report(app, "draftreport")
    content = report_file(app, "pdf", "draft_report_file")
    if not content or not content.startswith(b"%PDF"):
        raise Failed(f"the report is not a PDF: {(content or b'')[:20]!r}")
    app.state_file.with_suffix(".pdf").write_bytes(content)  # the docx step has the reader read it back
    ok(f"the PDF report renders ({len(content)} bytes, starts with %PDF)")


def word(app, args):
    """The final report: sign off and publish it. Its Word copy (python-docx, audit_engagement/report_docx.py)
    is Professional only (#341). On the free personal key there is no Word copy, and the PDF's pages say
    the report is not for commercial use and whose licence made it. On any other key there is a Word copy."""
    plan = page_licence(app).get("plan")  # none before release 2026.12.2: every key made a Word copy then
    text = publish(app, app.state["audit_id"])
    if plan != "personal":
        return word_copy(app, app.state["audit_id"], AUDIT, plan or "older")
    if report_file(app, "word", "report_file") is not None:
        raise Failed("the free personal key made a Word copy of the final report")
    for line in PERSONAL_LINES:
        if re.sub(r"\s+", "", line) not in text:
            raise Failed(f"the final report's PDF does not say {line!r}")
    ok("personal key: no Word copy, and the final PDF names the licence")


def pro(app, args):
    """Buying Professional after the free key (#341): the person pastes the new key in Settings, General
    (PUT /api/desktop/licence), and it counts at once, with no reinstall or restart. A new audit's final
    report then has a Word copy, and its PDF no free-licence line. A published report is not made again
    (workflow.check_publishable), so this is a second audit. The key comes from the environment
    (AEP_SMOKE_PRO_KEY) and is never printed."""
    if page_licence(app).get("plan") is None:
        ok("a release before licence plans: there is no Professional key to paste")
        return
    key = os.environ.get("AEP_SMOKE_PRO_KEY", "").strip()
    if not key:
        raise Failed("AEP_SMOKE_PRO_KEY is not set")
    _, answer = app.call("PUT", "/api/desktop/licence", body={"key": key})
    now = {name: answer.get(name) for name in ("plan", "state", "ends_at")}
    if now != {"plan": "pro", "state": "active", "ends_at": None}:
        raise Failed(f"the Professional key was not taken: {now}")
    page = page_licence(app)
    if page.get("plan") != "pro" or page.get("endsAt") is not None:
        raise Failed(f"the page does not show the Professional licence: plan {page.get('plan')!r}")
    ok("pasted the Professional key in Settings: the app is on the pro plan, with no end date")
    made = make_audit(app, AUDIT_PRO, app.state["entity_id"])
    text = publish(app, made)
    word_copy(app, made, AUDIT_PRO, "pro")
    for line in PERSONAL_LINES:
        if re.sub(r"\s+", "", line) in text:
            raise Failed(f"the Professional report's PDF still says {line!r}")
    ok("pro key: the final PDF has no free-licence line")


def runtime(app, args):
    """ONNX Runtime (local embeddings) loads, with the C++ runtime installed next to python.exe (#338)
    rather than one Windows or another program put in System32. Needs no running app."""
    import ctypes
    from ctypes import wintypes

    import onnxruntime  # noqa: F401

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetModuleHandleW.argtypes, kernel.GetModuleHandleW.restype = [wintypes.LPCWSTR], wintypes.HMODULE
    kernel.GetModuleFileNameW.argtypes = [wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
    here = os.path.normcase(os.path.dirname(sys.executable))
    for name in ("msvcp140.dll", "msvcp140_1.dll"):
        handle = kernel.GetModuleHandleW(name)
        if not handle:
            raise Failed(f"importing onnxruntime did not load {name}")
        path = ctypes.create_unicode_buffer(1024)
        kernel.GetModuleFileNameW(handle, path, 1024)
        if os.path.normcase(os.path.dirname(path.value)) != here:
            raise Failed(f"{name} was loaded from {path.value}, not from {here}")
    ok(f"onnxruntime imports, with msvcp140.dll and msvcp140_1.dll from {here}")


def ai_on(app, args):
    endpoint = f"http://127.0.0.1:{args.ai_port}/v1"
    body = {
        "provider": "openai_compatible",
        "endpoint": endpoint,
        "model_smart": "smoke-chat",
    }
    _, answer = app.call("PUT", "/api/desktop/ai", body=body)
    if answer != {"restart": True}:
        raise Failed(f"the AI form should ask for a restart: {answer}")
    started = time.monotonic()

    def restarted():
        try:
            _, now = app.call("GET", "/api/ai/settings/")
        except (Failed, OSError):  # the web server is restarting
            return None
        return now if now.get("provider") == "openai_compatible" else None

    app.wait("the launcher to restart the app with AI on", restarted, timeout=180, every=1)
    ok(f"the launcher restarted the app with AI on ({time.monotonic() - started:.0f}s)")


def docx_bytes(text):
    """A minimal Word document holding `text`."""
    files = {
        "[Content_Types].xml": '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        "_rels/.rels": '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>',
        "word/document.xml": '<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>'
        + text
        + "</w:t></w:r></w:p></w:body></w:document>",
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def multipart(fields, filename, content, kind):
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {kind}\r\n\r\n".encode() + content + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def docx(app, args):
    def documents():
        _, now = app.call("GET", "/api/ai/settings/")
        return (now.get("documents") or {}).get("counts") or {}

    before = documents()
    # the .docx, and the PDF report the pdf step saved (PDFs are read with pypdfium2)
    report = app.state_file.with_suffix(".pdf").read_bytes()
    for name, content, kind in [
        ("smoke-evidence.docx", docx_bytes(PHRASE), DOCX),
        ("smoke-report.pdf", report, "application/pdf"),
    ]:
        raw, form = multipart({"audit_id": app.state["audit_id"]}, name, content, kind)
        app.call("POST", "/api/audit_engagement/auditfile/", raw=raw, content_type=form)

    def read():
        counts = documents()
        if counts.get("failed", 0) > before.get("failed", 0):
            raise Failed(f"the document reader failed on the .docx or the PDF: {counts}")
        return counts if counts.get("done", 0) >= before.get("done", 0) + 2 else None

    counts = app.wait("the worker to read the .docx and the PDF in the sandbox", read, timeout=300)
    ok(f"the .docx and the PDF were read through the document reader on the worker ({counts})")


def search(app, args):
    def found():
        _, answer = app.call(
            "GET", "/api/search/?" + urllib.parse.urlencode({"q": PHRASE, "mode": "meaning", "type": "documents"})
        )
        hits = [row for row in answer.get("results", []) if row.get("title") == "smoke-evidence.docx"]
        return hits or None

    hits = app.wait("search by meaning to find the .docx", found, timeout=300, every=5)
    ok(f"search by meaning on the local model found the .docx (score {hits[0].get('score')})")


def backup(app, args):
    _, made = app.call("POST", "/api/desktop/backup", expect=(201,))
    _, where = app.call("GET", "/api/desktop/backup")
    path = Path(where["folder"]) / made["name"]
    if not path.is_file():
        raise Failed(f"the backup is not at {path}")
    app.save(backup=str(path))
    ok(f"backed up to {path} ({path.stat().st_size} bytes)")


def record(app, args):
    made = make_audit(app, AFTER_BACKUP, app.state["entity_id"])
    if not audits_named(app, AFTER_BACKUP):
        raise Failed("the audit made after the backup is not in the list")
    ok(f"made audit {made} after the backup")


def restored(app, args):
    signin(app, args)
    if audits_named(app, AFTER_BACKUP):
        raise Failed("the audit made after the backup is still there: the restore did not happen")
    if not audits_named(app, AUDIT):
        raise Failed("the audit from before the backup is gone")
    ok("the restore put back the data as it was at the backup")


def kept(app, args):
    signin(app, args)
    if not audits_named(app, AUDIT):
        raise Failed("the audit is gone after the upgrade")
    ok("the data is kept across the upgrade")
    if args.update_backup:
        _, where = app.call("GET", "/api/desktop/backup")
        found = sorted(Path(where["folder"]).glob("auditeasepro-*-update.zip"))
        if not found:
            raise Failed(f"no update backup in {where['folder']}")
        ok(f"the new version backed up first: {found[-1].name}")


def mcp(app, args):
    """The Claude Desktop extension's view: mcp.json points at this app, and its token reads the API.
    The token is never printed."""
    found = json.loads(Path(args.mcp).read_text(encoding="utf-8"))
    if found.get("url") != app.base or not found.get("token"):
        raise Failed(f"{args.mcp} points at {found.get('url')}, not {app.base}")
    app.call("GET", "/api/v1/audits/", headers={"Authorization": f"Bearer {found['token']}"}, expect=(200,))
    ok(f"mcp.json points at {app.base} and its token reads /api/v1/audits/")


def folder(app, args):
    _, where = app.call("GET", "/api/desktop/backup")
    print(where["folder"])


# ---- a stand-in for an OpenAI-compatible server ----


def embed(text, size=64):
    vector = [0.0] * size
    for word in re.findall(r"[a-z]+", text.lower()):
        vector[int(hashlib.sha256(word.encode()).hexdigest(), 16) % size] += 1.0
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / norm for value in vector] if any(vector) else [1.0 / math.sqrt(size)] * size


class FakeAi(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if self.path.endswith("/embeddings"):
            texts = body.get("input") or []
            texts = [texts] if isinstance(texts, str) else texts
            answer = {
                "data": [{"index": n, "embedding": embed(text)} for n, text in enumerate(texts)],
                "usage": {"prompt_tokens": sum(len(text.split()) for text in texts)},
            }
        elif self.path.endswith("/chat/completions"):
            answer = {
                "choices": [{"message": {"role": "assistant", "content": "{}"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }
        else:
            self.send_response(404)
            self.end_headers()
            return
        content = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *args):
        pass


def fake_ai(args):
    ThreadingHTTPServer(("127.0.0.1", args.ai_port), FakeAi).serve_forever()


STEPS = {
    "setup": setup,
    "signin": signin,
    "audit": audit,
    "pdf": pdf,
    "word": word,
    "pro": pro,
    "runtime": runtime,
    "ai-on": ai_on,
    "docx": docx,
    "search": search,
    "backup": backup,
    "record": record,
    "restored": restored,
    "kept": kept,
    "folder": folder,
    "mcp": mcp,
}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("step", choices=[*STEPS, "fake-ai"])
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--ai-port", type=int, default=8799)
    parser.add_argument("--state", default="smoke-state.json")
    parser.add_argument("--mcp", help="mcp: the path of mcp.json")
    parser.add_argument("--update-backup", action="store_true", help="kept: an update backup must exist")
    args = parser.parse_args(argv)
    if args.step == "fake-ai":
        return fake_ai(args)
    try:
        STEPS[args.step](App(args.port, args.state), args)
    except Failed as error:
        print(f"FAILED {args.step}: {error}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
