#!/usr/bin/env python3
"""TaskNest: a small multi-page demo web app (stdlib only) used for the QA example.

Pages: /signup (client + server validation), /settings (toggles + dropdown),
/items (add / delete list). State lives in memory; every request is appended to a
JSON-lines log so a test harness can read the server's own view of what happened.

KNOWN BUG (planted on purpose, see save_settings): the settings save handler reads
the wrong key for one toggle, so that toggle is never stored although the API
answers {"ok": true}.
"""
from __future__ import annotations

import html
import http.server
import json
import os
import re
import socketserver
import sys
import threading
import time
from pathlib import Path

LANGUAGES = {"en": "English", "de": "Deutsch", "fr": "Francais"}
BUG = os.environ.get("TASKNEST_BUG", "digest")  # or "language": the choice of language is never stored
TOGGLES = [
    ("email_notifications", "Email notifications"),
    ("weekly_digest", "Weekly digest"),
    ("public_profile", "Public profile"),
]


class State:
    def __init__(self, log_path: Path | None):
        self.lock = threading.Lock()
        self.log_path = log_path
        self.users: dict[str, dict] = {"admin": {"email": "admin@example.test"}}
        self.current_user: str | None = None
        self.settings = {"email_notifications": True, "weekly_digest": False, "public_profile": False, "language": "en"}
        self.items: list[dict] = [{"id": 1, "text": "Write release notes"}]
        self.next_id = 2

    def log(self, **rec):
        rec["t"] = round(time.time(), 3)
        if self.log_path:
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")


NAV = '<nav><a href="/">Home</a> <a href="/signup">Sign up</a> <a href="/settings">Settings</a> <a href="/items">My list</a></nav>'
CSS = """
body{font-family:system-ui,sans-serif;background:#f4f6f8;color:#1b2430;margin:0}
nav{background:#1b2430;padding:14px 28px}nav a{color:#dfe7ef;margin-right:22px;text-decoration:none;font-size:18px}
main{max-width:640px;margin:28px auto;background:#fff;padding:28px 34px;border-radius:10px;box-shadow:0 2px 8px #0002}
h1{margin-top:0;font-size:30px}label{display:block;margin:14px 0 4px;font-weight:600;font-size:17px}
input[type=text],input[type=password],input[type=email],select{width:100%;box-sizing:border-box;padding:10px;font-size:17px;border:1px solid #9aa7b5;border-radius:6px}
/* masked text input instead of type=password: Chrome's native Save-password bubble cannot be dismissed through the bridge (see README) */
input.pw{-webkit-text-security:disc}
button{margin-top:18px;background:#2457d6;color:#fff;border:0;padding:11px 22px;font-size:17px;border-radius:6px;cursor:pointer}
button.del{margin:0 0 0 12px;background:#b3261e;padding:6px 12px;font-size:15px}
.err{color:#b3261e;font-size:15px;min-height:18px;margin-top:3px}.ok{color:#1b7a3a;font-weight:700;margin-top:14px}
.row{display:flex;align-items:center;justify-content:space-between;padding:10px 0;border-bottom:1px solid #e3e8ee;font-size:18px}
ul{list-style:none;padding:0}li{display:flex;justify-content:space-between;padding:8px 0;border-bottom:1px solid #e3e8ee;font-size:18px}
"""


def page(title: str, body: str, script: str = "") -> bytes:
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8><title>{html.escape(title)}</title>"
            f"<style>{CSS}</style></head><body>{NAV}<main>{body}</main><script>{script}</script></body></html>").encode()


def home(st: State) -> bytes:
    who = html.escape(st.current_user) if st.current_user else "nobody yet"
    return page("TaskNest", f"<h1>TaskNest</h1><p>Signed in as: <b id=who>{who}</b></p><p>A tiny task app.</p>")


SIGNUP_JS = r"""
const f=document.getElementById('f');
const E={username:document.getElementById('e-username'),email:document.getElementById('e-email'),password:document.getElementById('e-password'),confirm:document.getElementById('e-confirm')};
function check(){
  const v=Object.fromEntries(new FormData(f).entries()); const e={};
  if(!/^[A-Za-z0-9_]{3,20}$/.test(v.username)) e.username='Username must be 3-20 letters, digits or underscores';
  if(!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(v.email)) e.email='Enter a valid email address';
  if(v.password.length<8) e.password='Password must be at least 8 characters';
  if(v.confirm!==v.password) e.confirm='Passwords do not match';
  return e;
}
function show(e){for(const k in E) E[k].textContent=e[k]||'';}
f.addEventListener('input',()=>{ if(f.dataset.touched) show(check()); });
f.addEventListener('submit',async ev=>{
  ev.preventDefault(); f.dataset.touched=1;
  const e=check(); show(e); if(Object.keys(e).length) return;
  const v=Object.fromEntries(new FormData(f).entries());
  const r=await fetch('/api/signup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(v)});
  const j=await r.json();
  if(!j.ok){show(j.errors||{}); return;}
  document.getElementById('main-body').innerHTML='<h1>Welcome, '+j.username+'!</h1><p class=ok id=done>Account created for '+j.email+'</p><p><a href="/settings">Go to settings</a></p>';
});
"""


def signup(st: State) -> bytes:
    body = """<div id=main-body><h1>Create your account</h1>
<form id=f novalidate>
<label for=username>Username</label><input type=text id=username name=username autocomplete=off><div class=err id=e-username></div>
<label for=email>Email</label><input type=text id=email name=email autocomplete=off><div class=err id=e-email></div>
<label for=password>Password</label><input type=text class=pw id=password name=password autocomplete=off><div class=err id=e-password></div>
<label for=confirm>Confirm password</label><input type=text class=pw id=confirm name=confirm autocomplete=off><div class=err id=e-confirm></div>
<button type=submit id=submit>Create account</button></form></div>"""
    return page("Sign up - TaskNest", body, SIGNUP_JS)


SETTINGS_JS = r"""
document.getElementById('save').addEventListener('click',async()=>{
  const body={language:document.getElementById('language').value};
  for(const t of document.querySelectorAll('input[type=checkbox]')) body[t.name]=t.checked;
  const r=await fetch('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const j=await r.json();
  document.getElementById('msg').textContent=j.ok?'Settings saved':'Could not save settings';
});
"""


def settings(st: State) -> bytes:
    who = html.escape(st.current_user or "guest")
    rows = "".join(
        f'<div class=row><label for="{k}" style="margin:0">{html.escape(lbl)}</label>'
        f'<input type=checkbox id="{k}" name="{k}" {"checked" if st.settings[k] else ""} style="width:24px;height:24px"></div>'
        for k, lbl in TOGGLES
    )
    opts = "".join(f'<option value="{k}" {"selected" if st.settings["language"] == k else ""}>{v}</option>' for k, v in LANGUAGES.items())
    body = (f"<h1>Settings</h1><p>Signed in as <b>{who}</b></p>{rows}"
            f'<label for=language>Language</label><select id=language name=language>{opts}</select>'
            '<button id=save type=button>Save settings</button><div class=ok id=msg role=status></div>')
    return page("Settings - TaskNest", body, SETTINGS_JS)


ITEMS_JS = r"""
const ul=document.getElementById('list');
function row(it){const li=document.createElement('li');li.dataset.id=it.id;li.innerHTML='<span></span><button class=del type=button>Delete</button>';
 li.firstChild.textContent=it.text;li.querySelector('button').setAttribute('aria-label','Delete '+it.text);
 li.querySelector('button').onclick=async()=>{await fetch('/api/items/'+it.id,{method:'DELETE'});li.remove();};return li;}
fetch('/api/items').then(r=>r.json()).then(j=>j.items.forEach(it=>ul.appendChild(row(it))));
document.getElementById('add').onclick=async()=>{
  const t=document.getElementById('newitem');if(!t.value.trim())return;
  const r=await fetch('/api/items',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:t.value})});
  ul.appendChild(row(await r.json()));t.value='';};
"""


def items(st: State) -> bytes:
    body = ('<h1>My list</h1><label for=newitem>New item</label><input type=text id=newitem name=newitem autocomplete=off>'
            '<button id=add type=button>Add item</button><ul id=list></ul>')
    return page("My list - TaskNest", body, ITEMS_JS)


def validate_signup(st: State, v: dict) -> dict:
    e = {}
    if not re.fullmatch(r"[A-Za-z0-9_]{3,20}", v.get("username", "")):
        e["username"] = "Username must be 3-20 letters, digits or underscores"
    elif v["username"].lower() in st.users:
        e["username"] = "That username is already taken"
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v.get("email", "")):
        e["email"] = "Enter a valid email address"
    if len(v.get("password", "")) < 8:
        e["password"] = "Password must be at least 8 characters"
    if v.get("confirm") != v.get("password"):
        e["confirm"] = "Passwords do not match"
    return e


def save_settings(st: State, v: dict) -> None:
    st.settings["email_notifications"] = bool(v.get("email_notifications"))
    # BUG (planted): wrong key, 'weekly_digest' is never read, so the toggle is never stored.
    st.settings["weekly_digest"] = bool(v.get("weekly_digest_enabled" if BUG == "digest" else "weekly_digest"))
    st.settings["public_profile"] = bool(v.get("public_profile"))
    if v.get("language") in LANGUAGES and BUG != "language":
        st.settings["language"] = v["language"]


def make_handler(st: State):
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, data: bytes, ctype="text/html; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj).encode(), "application/json")

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                return json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return {}

        def do_GET(self):
            with st.lock:
                p = self.path.split("?")[0]
                st.log(method="GET", path=p)
                if p == "/":
                    return self._send(200, home(st))
                if p == "/signup":
                    return self._send(200, signup(st))
                if p == "/settings":
                    return self._send(200, settings(st))
                if p == "/items":
                    return self._send(200, items(st))
                if p == "/api/items":
                    return self._json({"items": st.items})
                if p == "/favicon.ico":
                    return self._send(204, b"")
                self._send(404, page("Not found", "<h1>404</h1>"))

        def do_POST(self):
            v = self._body()
            with st.lock:
                p = self.path
                if p == "/api/signup":
                    safe = {k: v.get(k) for k in ("username", "email")}
                    errs = validate_signup(st, v)
                    st.log(method="POST", path=p, body=safe, errors=errs)
                    if errs:
                        return self._json({"ok": False, "errors": errs}, 422)
                    st.users[v["username"].lower()] = {"email": v["email"]}
                    st.current_user = v["username"]
                    return self._json({"ok": True, "username": html.escape(v["username"]), "email": html.escape(v["email"])})
                if p == "/api/settings":
                    save_settings(st, v)
                    st.log(method="POST", path=p, body=v, stored=dict(st.settings))
                    return self._json({"ok": True})
                if p == "/api/items":
                    it = {"id": st.next_id, "text": str(v.get("text", ""))[:200]}
                    st.next_id += 1
                    st.items.append(it)
                    st.log(method="POST", path=p, body=v)
                    return self._json(it)
                self._json({"ok": False}, 404)

        def do_DELETE(self):
            with st.lock:
                m = re.fullmatch(r"/api/items/(\d+)", self.path)
                st.log(method="DELETE", path=self.path)
                if m:
                    st.items = [i for i in st.items if i["id"] != int(m.group(1))]
                    return self._json({"ok": True})
                self._json({"ok": False}, 404)

    return H


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start(log_path: Path | None = None, port: int = 0):
    """Start the app on 127.0.0.1 in a background thread. Returns (server, state, base_url)."""
    st = State(log_path)
    srv = Server(("127.0.0.1", port), make_handler(st))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, st, f"http://127.0.0.1:{srv.server_address[1]}"


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    _, _, url = start(Path("requests.jsonl"), port)
    print("TaskNest on", url)
    threading.Event().wait()
