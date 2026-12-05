# -*- coding: utf-8 -*-
"""
ai_editor.py — مربع «عدّل المشروع بـ Claude» (للأدمن فقط)

الفكرة:
  الأدمن يكتب التعديل في الموقع ← Claude يدوّر في الكود ويجهّز التعديل ← الأدمن يشوف الـ diff ويوافق
  ← التعديل يتعمل Commit على GitHub ← Vercel/Railway يعمل Deploy لوحده.

مصمّم يشتغل على Vercel (serverless): مفيش thread في الخلفية — كل طلب لـ /aiedit/step بينفّذ
خطوة واحدة من Claude، والحالة كلها محفوظة في Redis، والمتصفح هو اللي بيكرّر الخطوات.

Variables المطلوبة:
  ANTHROPIC_API_KEY   مفتاح Anthropic (أو AI_KEY لو بيبدأ بـ sk-ant). الرصيد بيتخصم من حسابك في Anthropic
  GH_TOKEN            GitHub fine-grained token بصلاحية Contents: Read and write على الريبو
  GH_REPO             owner/repo اللي فيه bot.py (و index.html لو في نفس الريبو)
اختياري:
  AI_EDIT_BASE_URL    عنوان API بديل (وسيط). الافتراضي https://api.anthropic.com
                      لو متحدد لعنوان تاني، المفتاح بيتقري من AI_EDIT_KEY بس
  AI_EDIT_FILES       الافتراضي bot.py,index.html — لو index.html في ريبو تاني: owner/repo:index.html
                      ولو في مجلد فرعي: backend/bot.py
  GH_BRANCH           الافتراضي: الـ branch الأساسي للريبو
  AI_EDIT_MODEL       الافتراضي claude-sonnet-5-5
  AI_EDIT_MAX_USD     حد صرف الطلب الواحد (الافتراضي 1.5)
  AI_PRICE_IN / AI_PRICE_OUT   سعر المليون توكن (للتقدير فقط — الافتراضي 3 / 15)
"""
import os
import re
import json
import time
import base64
import difflib
import hashlib
import shutil
import tempfile
import posixpath
import subprocess
import threading
from urllib.parse import quote

import requests
from flask import Blueprint, request, jsonify, g

bp = Blueprint("aiedit", __name__)
_S = {}
_DL = threading.Lock()
_CTX = {}                      # كاش الملفات المحمّلة (بيفضل طالما الـ instance صاحي)
MAX_TURNS = 28
LEASE_SEC = 100


# ---------------------------------------------------------------- إعدادات
def _env(name, default=""):
    return (os.environ.get(name) or default).strip().strip("\"'")


_OFFICIAL = "https://api.anthropic.com"


def _base():
    b = _env("AI_EDIT_BASE_URL", _OFFICIAL).rstrip("/")
    return b[:-3] if b.endswith("/v1") else b


def _key():
    if _base() != _OFFICIAL:
        return _env("AI_EDIT_KEY")      # مفتاح Anthropic الرسمي ماينفعش يتبعت لأي وسيط
    for n in ("AI_EDIT_KEY", "ANTHROPIC_API_KEY"):
        v = _env(n)
        if v:
            return v
    v = _env("AI_KEY")
    return v if v.startswith("sk-ant") else ""


def _model():
    return _env("AI_EDIT_MODEL", "claude-sonnet-5-5")


def _files():
    out = {}
    for tok in _env("AI_EDIT_FILES", "bot.py,index.html").split(","):
        tok = tok.strip()
        if not tok:
            continue
        repo = ""
        if ":" in tok:
            repo, tok = tok.split(":", 1)
        tok = tok.strip().lstrip("/")
        out[posixpath.basename(tok)] = {"repo": repo.strip(), "path": tok}
    return out


def init(app, store_load, store_save, data_dir, kv_on=True):
    _S.update(load=store_load, save=store_save, kv=bool(kv_on),
              afile=os.path.join(data_dir, "aiedit.json"))
    app.register_blueprint(bp)


# ---------------------------------------------------------------- الحالة (Redis / ملف)
def _doc():
    try:
        d = _S["load"](_S["afile"])
    except Exception:
        d = {}
    if not isinstance(d, dict):
        d = {}
    d.setdefault("hist", [])
    d.setdefault("usd", 0.0)
    d.setdefault("tin", 0)
    d.setdefault("tout", 0)
    d.setdefault("credit", None)       # الرصيد اللي الأدمن سجّله (بالدولار)
    d.setdefault("base", 0.0)          # الصرف الإجمالي وقت تسجيل الرصيد
    return d


def _left(d):
    if d.get("credit") is None:
        return None
    return round(float(d["credit"]) - (d.get("usd", 0) - d.get("base", 0)), 4)


def _put(d):
    _S["save"](_S["afile"], d)


def _admin():
    return getattr(g, "role", None) == "admin"


def _deny():
    return jsonify(error="للأدمن بس"), 403


def _pub(j):
    if not j:
        return None
    hide = ("msgs", "ops", "lease", "refs", "finfo", "cancel")
    p = {k: v for k, v in j.items() if k not in hide}
    p["log"] = (j.get("log") or [])[-40:]
    p["max_usd"] = float(_env("AI_EDIT_MAX_USD", "1.5"))
    p["max_turns"] = MAX_TURNS
    return p


# ---------------------------------------------------------------- GitHub
def _gh(method, path, **kw):
    h = {"Authorization": "Bearer " + _env("GH_TOKEN"), "Accept": "application/vnd.github+json",
         "X-GitHub-Api-Version": "2022-11-28"}
    h.update(kw.pop("headers", {}))
    return requests.request(method, "https://api.github.com" + path, headers=h, timeout=60, **kw)


def _gh_err(r):
    try:
        m = r.json().get("message")
    except Exception:
        m = (r.text or "")[:150]
    return RuntimeError("GitHub %s: %s" % (r.status_code, m))


def _repo(spec):
    r = spec["repo"] or _env("GH_REPO")
    if not r:
        raise RuntimeError("GH_REPO مش متحدد في Variables")
    return r


def _branch_params():
    b = _env("GH_BRANCH")
    return {"ref": b} if b else {}


def _gh_sha(repo, path):
    r = _gh("GET", "/repos/%s/contents/%s" % (repo, quote(path)), params=_branch_params(),
            headers={"Accept": "application/vnd.github.object+json"})
    if r.status_code == 200:
        j = r.json()
        if isinstance(j, dict) and j.get("sha"):
            return j["sha"]
    d = posixpath.dirname(path)
    r = _gh("GET", "/repos/%s/contents%s" % (repo, ("/" + quote(d)) if d else ""), params=_branch_params())
    if r.status_code != 200:
        raise _gh_err(r)
    for it in r.json():
        if it.get("path") == path:
            return it["sha"]
    raise RuntimeError("الملف مش موجود في GitHub: " + path)


def _gh_blob(repo, sha):
    r = _gh("GET", "/repos/%s/git/blobs/%s" % (repo, sha), headers={"Accept": "application/vnd.github.raw+json"})
    if r.status_code != 200:
        raise _gh_err(r)
    return r.content.decode("utf-8")


def src_read(label):
    spec = _files()[label]
    repo = _repo(spec)
    sha = _gh_sha(repo, spec["path"])
    return _gh_blob(repo, sha), sha


def src_blob(label, sha):
    return _gh_blob(_repo(_files()[label]), sha)


def src_write(label, text, old_sha, msg):
    spec = _files()[label]
    body = {"message": msg[:200], "content": base64.b64encode(text.encode("utf-8")).decode(), "sha": old_sha}
    b = _env("GH_BRANCH")
    if b:
        body["branch"] = b
    r = _gh("PUT", "/repos/%s/contents/%s" % (_repo(spec), quote(spec["path"])), json=body)
    if r.status_code not in (200, 201):
        raise _gh_err(r)
    j = r.json()
    return j["content"]["sha"], j["commit"]["sha"]


# ---------------------------------------------------------------- فحوصات
def _pycheck(label, text):
    if not label.endswith(".py"):
        return None
    try:
        compile(text, label, "exec")
        return None
    except SyntaxError as e:
        return "%s سطر %s: %s" % (label, e.lineno, e.msg)


_SCRIPT_RX = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.S | re.I)


def _js_blocks(html):
    out = []
    for m in _SCRIPT_RX.finditer(html):
        at = m.group(1)
        if re.search(r"\bsrc\s*=", at, re.I):
            continue
        t = re.search(r"type\s*=\s*[\"']?([^\"'\s>]+)", at, re.I)
        t = t.group(1).lower() if t else ""
        if t in ("", "text/javascript", "application/javascript", "module"):
            out.append((t == "module", m.group(2)))
    return out


def _jscheck(label, orig, new):
    """بيفحص بـ node (لو موجود) البلوكات اللي اتغيّرت بس. بيرجّع (errors, checked)."""
    if not label.endswith((".html", ".htm")):
        return [], True
    node = shutil.which("node")
    if not node:
        return [], False
    ob, nb = _js_blocks(orig), _js_blocks(new)
    errs = []
    for i, (mod, code) in enumerate(nb):
        if i < len(ob) and ob[i][1] == code:
            continue
        with tempfile.NamedTemporaryFile("w", suffix=".mjs" if mod else ".js", delete=False, encoding="utf-8") as f:
            f.write(code)
            p = f.name
        try:
            r = subprocess.run([node, "--check", p], capture_output=True, timeout=30)
            if r.returncode != 0:
                errs.append("%s (سكريبت #%d): %s" % (label, i + 1, r.stderr.decode("utf-8", "ignore").strip()[:300]))
        except Exception:
            pass
        finally:
            try:
                os.remove(p)
            except OSError:
                pass
    return errs, True


_SENSITIVE = re.compile(r"(g\.role|ADMIN_OK|read_token_ex|needs_admin|def guard|APP_PASS|SECRET_KEY|"
                        r"check_password_hash|_ADMIN_WRITE|X-Token)")


def _make_diff(O, W):
    out = {}
    for lb in W:
        if lb not in O or W[lb] == O[lb]:
            continue
        a, b = O[lb].split("\n"), W[lb].split("\n")
        p = 0
        while p < len(a) and p < len(b) and a[p] == b[p]:
            p += 1
        s = 0
        while s < len(a) - p and s < len(b) - p and a[-1 - s] == b[-1 - s]:
            s += 1
        lo = max(0, p - 3)
        am, bm = a[lo:len(a) - s], b[lo:len(b) - s]
        lines = list(difflib.unified_diff(am, bm, "a/" + lb, "b/" + lb, n=3, lineterm=""))

        def fix(m):
            n1 = int(m.group(1)) + lo
            n2 = int(m.group(3)) + lo
            return "@@ -%d%s +%d%s @@" % (n1, m.group(2) or "", n2, m.group(4) or "")
        lines = [re.sub(r"^@@ -(\d+)(,\d+)? \+(\d+)(,\d+)? @@", fix, l) if l.startswith("@@") else l for l in lines]
        out[lb] = "\n".join(lines)[:70000]
    return out


# ---------------------------------------------------------------- سياق الملفات (لكل job)
class _Ctx:
    def __init__(self, j):
        self.W, self.O, self.refs = {}, {}, dict(j.get("refs") or {})
        self.nops = 0
        self.j = j

    def get(self, lb):
        if lb not in _files():
            raise KeyError("الملف مش متاح: %s (المتاح: %s)" % (lb, ", ".join(_files())))
        if lb not in self.W:
            t, ref = src_read(lb)
            want = self.refs.get(lb)
            if want and want != ref:
                raise RuntimeError("الملف %s اتغيّر على GitHub وإنت شغال — ابدأ الطلب من الأول" % lb)
            self.refs[lb] = ref
            self.O[lb] = t
            for op in self.j.get("ops") or []:
                if op["f"] == lb:
                    if t.count(op["o"]) != 1:
                        raise RuntimeError("تعذّر إعادة بناء التعديلات — ابدأ من الأول")
                    t = t.replace(op["o"], op["n"], 1)
            self.W[lb] = t
        return self.W[lb]


def _ctx_for(j):
    c = _CTX.get(j["id"])
    if c is None or c.nops != len(j.get("ops") or []):
        for k in list(_CTX)[:-3]:
            _CTX.pop(k, None)
        c = _Ctx(j)
        c.nops = len(j.get("ops") or [])
        _CTX[j["id"]] = c
    c.j = j
    return c


# ---------------------------------------------------------------- أدوات Claude
def _cut(s, n):
    s = s.rstrip("\n")
    return s if len(s) <= n else s[:n] + "\n…[مقطوع]"


def t_grep(c, a):
    text = c.get(str(a.get("file") or ""))
    try:
        rx = re.compile(str(a.get("pattern") or ""), re.I)
    except re.error as e:
        return "regex غلط: %s" % e, True
    ctx = max(0, min(3, int(a.get("context") or 0)))
    mx = max(1, min(50, int(a.get("max") or 25)))
    lines = text.split("\n")
    out, n, last = [], 0, -1
    for i, l in enumerate(lines):
        if rx.search(l):
            n += 1
            if n > mx:
                out.append("… فيه نتايج أكتر — ضيّق البحث")
                break
            for k in range(max(0, i - ctx), min(len(lines), i + ctx + 1)):
                if k > last:
                    s = lines[k]
                    out.append("%d: %s%s" % (k + 1, s[:200], " …[+%d]" % (len(s) - 200) if len(s) > 200 else ""))
                    last = k
    return _cut("\n".join(out) or "مفيش نتايج", 9000), False


def t_read(c, a):
    text = c.get(str(a.get("file") or ""))
    lines = text.split("\n")
    st = max(1, int(a.get("start") or 1))
    en = min(len(lines), int(a.get("end") or st + 80), st + 249)
    out, tot = [], 0
    for k in range(st - 1, en):
        s = lines[k]
        row = "%d: %s%s" % (k + 1, s[:1500], " …[مقطوع]" if len(s) > 1500 else "")
        tot += len(row)
        if tot > 12000:
            out.append("… وقفت عند حد الحجم، كمّل من سطر %d" % (k + 1))
            break
        out.append(row)
    return "\n".join(out) or "المدى فاضي (الملف %d سطر)" % len(lines), False


def t_replace(c, a, ops):
    lb = str(a.get("file") or "")
    text = c.get(lb)
    old, new = str(a.get("old") or ""), str(a.get("new") if a.get("new") is not None else "")
    if not old:
        return "old فاضي", True
    if old == new:
        return "old و new نفس الكلام", True
    if len(new) > 60000 or len(ops) >= 80:
        return "التعديل كبير زيادة — قسّمه", True
    n = text.count(old)
    if n == 0:
        return "old مش موجود بالظبط (راجع المسافات/الـ indentation) — استخدم read/grep وانسخه زي ما هو", True
    if n > 1:
        return "old موجود %d مرات — زوّد سطور حواليه عشان يبقى فريد" % n, True
    pos = text.index(old)
    c.W[lb] = text[:pos] + new + text[pos + len(old):]
    ops.append({"f": lb, "o": old, "n": new})
    ln = text.count("\n", 0, pos) + 1
    return "تمام — اتعدّل عند سطر %d" % ln, False


SYSTEM = """You are a careful senior engineer editing the "TorFlix" project through an admin-only chat box. The admin writes requests in Egyptian Arabic.

Project:
- bot.py: Flask backend (Arabic comments/messages, ~14k lines). Token auth; guard() protects routes; admin checks use g.role == "admin"; storage via store_load/store_save.
- index.html: the whole web/TV/Android frontend in one file (~20k lines). It contains an embedded TV page inside <script type="text/plain" id="tv-src"> (a separate copy of the UI); edit that part only if the request is about TV.

Rules:
1. You cannot see whole files. Use `grep` to locate code, `read` to view ranges, then `replace` for surgical edits. `old` must match the file exactly (including indentation) and exactly once; include enough surrounding context.
2. Keep the existing style, naming, Arabic UI text and RTL. Reuse existing helpers (api(), esc(), $(), store_load/store_save, ...) instead of inventing new ones — grep to confirm anything you call really exists.
3. Make the smallest change that fully satisfies the request. No refactors, renames, reformatting or deletions of unrelated code. Batch several `replace` calls in one turn when they are independent.
4. Never weaken authentication, admin checks, rate limits or secret handling, and never log/print secrets, unless the admin explicitly asks for exactly that.
5. New backend routes that change data must check g.role == "admin" unless the request says otherwise. Escape user content in HTML.
6. After editing, `read` the changed region once to verify, then call `finish`.
7. If the request is unclear, risky or impossible, do not guess: call `finish` with a short question/explanation and make no edits.
8. The admin may attach a screenshot of the problem. You cannot browse the live site, so use the screenshot only to understand what they mean, then locate the code with grep.
9. `finish.summary` is shown to the admin: Egyptian Arabic, short bullets — what changed, in which file, and anything they must do (new env var, restart)."""

TOOLS = [
    {"name": "grep", "description": "Case-insensitive regex search in one file. Returns matching lines with line numbers.",
     "input_schema": {"type": "object", "properties": {
         "file": {"type": "string"}, "pattern": {"type": "string"},
         "context": {"type": "integer", "description": "context lines 0-3"},
         "max": {"type": "integer", "description": "max matches (default 25)"}}, "required": ["file", "pattern"]}},
    {"name": "read", "description": "Read lines start..end (1-based, inclusive, max 250 lines per call).",
     "input_schema": {"type": "object", "properties": {
         "file": {"type": "string"}, "start": {"type": "integer"}, "end": {"type": "integer"}},
         "required": ["file", "start"]}},
    {"name": "replace", "description": "Replace exactly one occurrence of `old` with `new` in a file. `old` must match exactly once.",
     "input_schema": {"type": "object", "properties": {
         "file": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}},
         "required": ["file", "old", "new"]}},
    {"name": "finish", "description": "Finish the task (or ask the admin a question). The admin will review the diff before anything is applied.",
     "input_schema": {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}},
]


def _cost(u):
    pi, po = float(_env("AI_PRICE_IN", "3") or 3), float(_env("AI_PRICE_OUT", "15") or 15)
    return ((u.get("input_tokens", 0) + 1.25 * u.get("cache_creation_input_tokens", 0)
             + 0.1 * u.get("cache_read_input_tokens", 0)) * pi + u.get("output_tokens", 0) * po) / 1e6


def _clean(content):
    out = []
    for b in content or []:
        if b.get("type") == "text" and b.get("text"):
            out.append({"type": "text", "text": b["text"]})
        elif b.get("type") == "tool_use":
            out.append({"type": "tool_use", "id": b["id"], "name": b["name"], "input": b.get("input") or {}})
    return out


def _cache_mark(msgs):
    for m in msgs:
        if isinstance(m.get("content"), list):
            for b in m["content"]:
                b.pop("cache_control", None)
    last = msgs[-1]
    if isinstance(last["content"], str):
        last["content"] = [{"type": "text", "text": last["content"]}]
    if last["content"]:
        last["content"][-1]["cache_control"] = {"type": "ephemeral"}


def _claude(system, msgs):
    body = {"model": _model(), "max_tokens": 6000, "tools": TOOLS, "messages": msgs,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]}
    hdr = {"x-api-key": _key(), "anthropic-version": "2023-06-01", "content-type": "application/json"}
    base = _base()
    if not base.startswith("https://"):
        raise RuntimeError("AI_EDIT_BASE_URL لازم يبدأ بـ https://")
    if base != _OFFICIAL:
        hdr["authorization"] = "Bearer " + _key()      # بعض الوسطاء بيطلبوه بالشكل ده
    r = None
    for i in range(3):
        r = requests.post(base + "/v1/messages", headers=hdr, json=body, timeout=(10, 110))
        if r.status_code in (429, 500, 502, 503, 529) and i < 2:
            time.sleep(2 + 3 * i)
            continue
        break
    if r.status_code != 200:
        try:
            m = r.json().get("error", {}).get("message", "")
        except Exception:
            m = (r.text or "")[:200]
        if "credit balance" in m.lower():
            m = "رصيد Anthropic خلص — اشحن من console.anthropic.com وكمّل"
        raise RuntimeError("Claude %s: %s" % (r.status_code, m))
    return r.json()


# ---------------------------------------------------------------- خطوة واحدة
def _validate(c, snap_ok=True):
    errs, warns = [], []
    nojs = False
    for lb, t in c.W.items():
        if t == c.O.get(lb):
            continue
        e = _pycheck(lb, t)
        if e and _pycheck(lb, c.O[lb]) is None:
            errs.append("خطأ syntax: " + e)
        je, checked = _jscheck(lb, c.O[lb], t)
        errs += ["خطأ JavaScript: " + x for x in je]
        nojs = nojs or not checked
    if nojs:
        warns.append("⚠️ مفيش node على السيرفر، فكود JavaScript ماتفحصش آليًا — راجع التعديل بعينك كويس")
    diff = _make_diff(c.O, c.W)
    chg = "\n".join(l for d in diff.values() for l in d.split("\n") if l[:1] in "+-" and l[:3] not in ("+++", "---"))
    if _SENSITIVE.search(chg):
        warns.append("⚠️ التعديل بيلمس كود الصلاحيات/الأمان — راجعه بحرص")
    return errs, warns, diff


def _step(jid, resume=False):
    with _DL:
        d = _doc()
        j = d.get("job")
        if not j or j.get("id") != jid:
            return None, "الطلب مش موجود", 404
        if resume and j["status"] == "error" and j.get("msgs"):
            j["status"], j["error"] = "running", ""
        if j["status"] != "running":
            return j, None, 200
        now = time.time()
        if j.get("lease") and now - j["lease"] < LEASE_SEC:
            return j, "busy", 200
        if j.get("lease"):
            j["stalls"] = j.get("stalls", 0) + 1
            if j["stalls"] >= 3:
                j.update(status="error", lease=0,
                         error="الخطوة بتتقطع (غالبًا حد وقت Vercel) — زوّد maxDuration لـ 60 في vercel.json وكمّل")
                _put(d)
                return j, None, 200
        if j.get("cancel"):
            j.update(status="cancelled", lease=0)
            _put(d)
            return j, None, 200
        j["lease"] = now
        _put(d)

    log, ops = [], j["ops"]
    err_msg = None
    fin = None
    try:
        c = _ctx_for(j)
        info = "\n".join("- %s: %s" % (k, v) for k, v in (j.get("finfo") or {}).items())
        system = SYSTEM + "\n\nFiles you can edit:\n" + info
        msgs = j["msgs"]
        _cache_mark(msgs)
        resp = _claude(system, msgs)
        u = resp.get("usage") or {}
        cost = _cost(u)
        j["usd"] = round(j.get("usd", 0) + cost, 4)
        content = _clean(resp.get("content"))
        msgs.append({"role": "assistant", "content": content or [{"type": "text", "text": "…"}]})
        tus = [b for b in content if b["type"] == "tool_use"]
        results = []
        n0, snap = len(ops), {}
        if not tus:
            txt = " ".join(b["text"] for b in content if b["type"] == "text").strip()
            fin = txt or "خلصت."
        elif resp.get("stop_reason") == "max_tokens":
            results = [{"type": "tool_result", "tool_use_id": b["id"], "is_error": True,
                        "content": "ردّك اتقطع (طويل). اعمل تعديلات أصغر."} for b in tus]
        else:
            for b in tus:
                a, nm, out, bad = b["input"], b["name"], "", False
                try:
                    if nm in ("grep", "read", "replace"):
                        lb = str(a.get("file") or "")
                        c.get(lb)
                        if nm == "replace":
                            snap.setdefault(lb, c.W[lb])
                            out, bad = t_replace(c, a, ops)
                            if not bad:
                                log.append("✏️ تعديل في %s" % lb)
                        elif nm == "grep":
                            out, bad = t_grep(c, a)
                            log.append("🔍 بحث «%s» في %s" % (str(a.get("pattern"))[:40], lb))
                        else:
                            out, bad = t_read(c, a)
                            log.append("📖 قراءة %s من سطر %s" % (lb, a.get("start")))
                    elif nm == "finish":
                        fin = str(a.get("summary") or "").strip() or "خلصت."
                        out = "ok"
                    else:
                        out, bad = "أداة مش معروفة", True
                except KeyError as e:
                    out, bad = str(e.args[0]), True
                except (TypeError, ValueError) as e:
                    out, bad = "مدخلات غلط: %s" % e, True
                results.append({"type": "tool_result", "tool_use_id": b["id"], "content": out or "ok",
                                **({"is_error": True} if bad else {})})
            # فحص syntax بعد كل تعديلات الخطوة؛ لو فيه خطأ نرجّع الخطوة كلها
            if len(ops) > n0:
                bad_syn = None
                for lb, before in snap.items():
                    e = _pycheck(lb, c.W[lb])
                    if e and _pycheck(lb, before) is None:
                        bad_syn = e
                if bad_syn:
                    for lb, before in snap.items():
                        c.W[lb] = before
                    del ops[n0:]
                    log.append("↩️ رجّعت تعديل فيه خطأ syntax")
                    for r in results:
                        if r["content"].startswith("تمام"):
                            r["content"] = "اتلغى: الكود بقى فيه خطأ syntax (%s). صلّحه وجرّب تاني." % bad_syn
                            r["is_error"] = True
                    fin = None
            if fin is not None:
                errs, warns, diff = _validate(c)
                if errs and j.get("fin_try", 0) < 2:
                    j["fin_try"] = j.get("fin_try", 0) + 1
                    for r in results:
                        if r["content"] == "ok":
                            r["content"] = "الفحص فشل، صلّح وكمّل:\n" + "\n".join(errs)[:1500]
                            r["is_error"] = True
                    fin = None
                elif errs:
                    err_msg = "الفحص فشل: " + " | ".join(errs)[:300]
                else:
                    j["checks"], j["diff"] = warns, diff
        if results:
            msgs.append({"role": "user", "content": results})
        c.nops = len(ops)
        j["refs"] = c.refs
        j["turn"] = j.get("turn", 0) + 1
        j["log"] = ((j.get("log") or []) + log)[-60:]
        if not tus and fin:                     # Claude رد بنص من غير أدوات = سؤال/شرح
            j["diff"], j["checks"] = _make_diff(c.O, c.W), []
        if err_msg:
            j.update(status="error", error=err_msg)
        elif fin is not None:
            j.update(status="review", summary=fin, noop=not ops,
                     files=sorted({o["f"] for o in ops}))
            j["checks"] = j.get("checks") or []
            j["diff"] = j.get("diff") or {}
        elif j["turn"] >= MAX_TURNS:
            j.update(status="error", error="وصلت للحد الأقصى من الخطوات — قسّم الطلب لطلبات أصغر")
        elif j.get("left0") is not None and j["usd"] >= j["left0"]:
            j.update(status="error", error="الرصيد المسجّل خلص (%.2f$)" % j["usd"])
        elif j["usd"] >= float(_env("AI_EDIT_MAX_USD", "1.5") or 1.5):
            j.update(status="error", error="وصلت لحد الصرف للطلب الواحد (%.2f$)" % j["usd"])
        if u:
            j["_u"] = u
    except Exception as e:
        j.update(status="error", error=str(e)[:400])
        u = {}
    with _DL:
        d = _doc()
        d["usd"] = round(d.get("usd", 0) + (j.get("usd", 0) - (d.get("job") or {}).get("usd", 0)), 4)
        uu = j.pop("_u", {}) or {}
        d["tin"] += uu.get("input_tokens", 0) + uu.get("cache_creation_input_tokens", 0) + uu.get("cache_read_input_tokens", 0)
        d["tout"] += uu.get("output_tokens", 0)
        j["lease"] = 0
        j["stalls"] = 0
        d["job"] = j
        _put(d)
    return j, None, 200


# ---------------------------------------------------------------- الراوتس
@bp.get("/aiedit/status")
def ai_status():
    if not _admin():
        return _deny()
    d = _doc()
    miss = []
    if not _key():
        miss.append("ANTHROPIC_API_KEY (مفتاح Anthropic)" if _base() == _OFFICIAL else "AI_EDIT_KEY (مفتاح الوسيط)")
    if not _env("GH_TOKEN"):
        miss.append("GH_TOKEN (توكن GitHub بصلاحية Contents: Read and write)")
    if not _env("GH_REPO") and not all(v["repo"] for v in _files().values()):
        miss.append("GH_REPO (owner/repo)")
    if not _S.get("kv"):
        miss.append("Redis (Upstash/KV) — لازم عشان الحالة تفضل محفوظة")
    return jsonify(ok=True, missing=miss, model=_model(), files=list(_files()),
                   usd=round(d.get("usd", 0), 4), credit=d.get("credit"), left=_left(d), tin=d.get("tin", 0), tout=d.get("tout", 0),
                   job=_pub(d.get("job")), hist=[{k: h.get(k) for k in ("id", "t", "req", "summary", "usd", "files", "undone")}
                                                 for h in d.get("hist", [])[-12:]][::-1])


@bp.post("/aiedit/credit")
def ai_credit():
    if not _admin():
        return _deny()
    try:
        v = float((request.get_json(silent=True) or {}).get("amount"))
    except (TypeError, ValueError):
        return jsonify(error="اكتب رقم"), 400
    if not 0 <= v <= 10000:
        return jsonify(error="رقم غلط"), 400
    with _DL:
        d = _doc()
        d["credit"], d["base"] = round(v, 4), d.get("usd", 0)
        _put(d)
    return jsonify(ok=True, left=round(v, 4))


@bp.post("/aiedit/start")
def ai_start():
    if not _admin():
        return _deny()
    b = request.get_json(silent=True) or {}
    req = str(b.get("request") or "").strip()[:4000]
    if len(req) < 5:
        return jsonify(error="اكتب التعديل المطلوب"), 400
    if not _key():
        return jsonify(error="ضيف ANTHROPIC_API_KEY (أو AI_EDIT_KEY لو بتستخدم وسيط) في Variables"), 400
    if not _env("GH_TOKEN"):
        return jsonify(error="ضيف GH_TOKEN و GH_REPO في Variables"), 400
    with _DL:
        d = _doc()
        j = d.get("job")
        if j and j.get("status") == "running" and j.get("lease") and time.time() - j["lease"] < LEASE_SEC:
            return jsonify(error="فيه طلب شغّال دلوقتي"), 409
        left0 = _left(d)
    if left0 is not None and left0 <= 0.01:
        return jsonify(error="الرصيد المسجّل خلص — اشحن في Anthropic وحدّث الرصيد من المربع"), 400
    finfo, refs = {}, {}
    try:
        for lb in _files():
            t, ref = src_read(lb)
            finfo[lb] = "%d lines, %d KB" % (t.count("\n") + 1, len(t) // 1024)
            refs[lb] = ref
    except Exception as e:
        return jsonify(error=str(e)[:300]), 500
    img = str(b.get("image") or "")
    first = "Admin request (Egyptian Arabic):\n" + req
    if img:
        m = re.match(r"data:(image/(?:jpeg|png|webp));base64,([A-Za-z0-9+/=]+)$", img)
        if not m or len(img) > 450000:
            return jsonify(error="الصورة مش مناسبة أو كبيرة"), 400
        first = [{"type": "image", "source": {"type": "base64", "media_type": m.group(1), "data": m.group(2)}},
                 {"type": "text", "text": first + "\n(The admin attached a screenshot above.)"}]
    jid = "j" + format(int(time.time() * 1000), "x")
    job = {"id": jid, "req": req, "status": "running", "t": int(time.time()), "turn": 0, "usd": 0.0,
           "log": ["🚀 بدأت — قريت الملفات"], "left0": left0, "ops": [], "refs": refs, "finfo": finfo, "files": [],
           "msgs": [{"role": "user", "content": first}]}
    with _DL:
        d = _doc()
        d["job"] = job
        _put(d)
    return jsonify(ok=True, id=jid)


@bp.post("/aiedit/step")
def ai_step():
    if not _admin():
        return _deny()
    b = request.get_json(silent=True) or {}
    j, why, code = _step(str(b.get("id") or ""), bool(b.get("resume")))
    if why and why != "busy":
        return jsonify(error=why), code
    return jsonify(ok=True, busy=(why == "busy"), job=_pub(j))


@bp.post("/aiedit/cancel")
def ai_cancel():
    if not _admin():
        return _deny()
    with _DL:
        d = _doc()
        j = d.get("job")
        if j and j.get("status") == "running":
            j["cancel"] = True
            if not j.get("lease") or time.time() - j["lease"] >= LEASE_SEC:
                j["status"] = "cancelled"
            _put(d)
    return jsonify(ok=True)


@bp.post("/aiedit/reject")
def ai_reject():
    if not _admin():
        return _deny()
    with _DL:
        d = _doc()
        j = d.get("job")
        if j and j.get("status") == "review":
            j["status"] = "rejected"
            _put(d)
    return jsonify(ok=True)


def _revert_file(x):
    cur_ref = src_read(x["f"])[1]
    if cur_ref != x["new"]:
        raise RuntimeError("%s اتعدّل بعد كده — مينفعش تراجع تلقائي" % x["f"])
    src_write(x["f"], src_blob(x["f"], x["old"]), cur_ref, "Undo AI edit")


@bp.post("/aiedit/apply")
def ai_apply():
    if not _admin():
        return _deny()
    jid = str((request.get_json(silent=True) or {}).get("id") or "")
    d = _doc()
    j = d.get("job")
    if not j or j.get("id") != jid or j.get("status") != "review" or not j.get("ops"):
        return jsonify(error="مفيش تعديل مستني التطبيق"), 400
    new, refs = {}, {}
    try:
        for lb in {o["f"] for o in j["ops"]}:
            t, ref = src_read(lb)
            orig_t = t
            for op in j["ops"]:
                if op["f"] != lb:
                    continue
                if t.count(op["o"]) != 1:
                    return jsonify(error="%s اتغيّر على GitHub من وقت الطلب — اطلب التعديل تاني" % lb), 409
                t = t.replace(op["o"], op["n"], 1)
            e = _pycheck(lb, t)
            if e and _pycheck(lb, orig_t) is None:
                return jsonify(error="خطأ syntax: " + e), 400
            new[lb], refs[lb] = t, ref
    except Exception as e:
        return jsonify(error=str(e)[:300]), 500
    done = []
    try:
        for lb, t in new.items():
            nref, commit = src_write(lb, t, refs[lb], "AI edit: " + j["req"][:80])
            done.append({"f": lb, "old": refs[lb], "new": nref, "commit": commit})
    except Exception as e:
        for x in reversed(done):
            try:
                _revert_file(x)
            except Exception:
                pass
        return jsonify(error="فشل الـ commit: " + str(e)[:250]), 500
    with _DL:
        d = _doc()
        d["hist"].append({"id": jid, "t": int(time.time()), "req": j["req"][:200], "summary": (j.get("summary") or "")[:600],
                          "usd": j.get("usd", 0), "files": done, "undone": False})
        d["hist"] = d["hist"][-30:]
        if d.get("job") and d["job"].get("id") == jid:
            d["job"]["status"] = "applied"
        _put(d)
    return jsonify(ok=True, files=[x["f"] for x in done])


@bp.post("/aiedit/undo")
def ai_undo():
    if not _admin():
        return _deny()
    jid = str((request.get_json(silent=True) or {}).get("id") or "")
    d = _doc()
    h = next((x for x in d["hist"] if x["id"] == jid), None)
    if not h or h.get("undone"):
        return jsonify(error="مش موجود أو اتراجع عنه"), 404
    try:
        for x in reversed(h["files"]):
            _revert_file(x)
    except Exception as e:
        return jsonify(error=str(e)[:300]), 409
    with _DL:
        d = _doc()
        for x in d["hist"]:
            if x["id"] == jid:
                x["undone"] = True
        _put(d)
    return jsonify(ok=True)
