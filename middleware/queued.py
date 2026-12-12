"""Logins IPTV Boss has accepted but not made yet.

While IPTV Boss runs a server sync (after every desktop close and on its schedule, 20 to 30
minutes each), a new user sent to its API is queued, not made: IPTV Boss answers 202 with
liveApplied false and makes the user when the sync ends. Panelr hands the customer that login at
once, so until IPTV Boss makes it the middleware plays it through a stand-in: an existing, enabled
user on the same layout. Requests go to IPTV Boss under the stand-in's login, answers come back
under the customer's own, and the customer's own category picks apply throughout. The moment IPTV
Boss knows the login, the stand-in is dropped.
"""
import contextvars
import json
import logging
import os
import re
import time
from urllib.parse import quote, quote_plus

log = logging.getLogger("middleware")

KEEP_SECONDS = 6 * 3600       # a queued login is played through a stand-in for at most this long
RECHECK_SECONDS = 30          # how often IPTV Boss is asked whether it has made the login yet

# The swap in force for the request being handled: (user, password, stand-in user, stand-in password)
swap = contextvars.ContextVar("queued_login_swap", default=None)


def is_queued_answer(status, body):
    """True when IPTV Boss accepted a new user but has not made it (a server sync is running)."""
    if status != 202:
        return False
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return False
    if not isinstance(data, dict) or data.get("liveApplied") is not False:
        return False
    state = str(data.get("state") or data.get("status") or "").lower()
    return data.get("errorCode") == "live_apply_deferred" or state in ("accepted", "pending_replay", "queued")


def layout_passwords(user):
    """{layout id: password} of an IPTV Boss user record."""
    out = {}
    for lp in user.get("layoutPasswords") or []:
        try:
            out[int(lp.get("layoutId"))] = str(lp.get("password") or "")
        except (TypeError, ValueError, AttributeError):
            continue
    return {k: v for k, v in out.items() if v}


class QueuedLogins:
    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "queued-logins.json")
        self.entries = {}         # username -> {"passwords": {password: layout}, "standins": {layout: [user, password]}, "at": t}
        self._checked = {}        # username -> when IPTV Boss was last asked about it
        self._load()

    # ---- storage ------------------------------------------------------------

    def _load(self):
        try:
            with open(self.path) as f:
                raw = json.load(f)
        except (OSError, ValueError):
            return
        now = time.time()
        for name, e in (raw or {}).items():
            try:
                if now - float(e["at"]) < KEEP_SECONDS:
                    e["passwords"] = {str(p): int(l) for p, l in e["passwords"].items()}
                    e["standins"] = {int(l): list(s) for l, s in (e.get("standins") or {}).items()}
                    self.entries[name] = e
            except (KeyError, TypeError, ValueError):
                continue

    def _save(self):
        try:
            tmp = self.path + ".tmp"
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                json.dump(self.entries, f)
            os.replace(tmp, self.path)
        except OSError:
            log.exception("could not save the queued logins")

    # ---- what the panel sent --------------------------------------------------

    def add(self, request_body):
        """Remember a queued user from the create the panel sent. Returns the username, or None."""
        try:
            body = json.loads(request_body)
        except (ValueError, TypeError):
            return None
        name = str((body or {}).get("userName") or "").strip()
        pw = {p: l for l, p in layout_passwords(body).items()}
        if not name or not pw:
            return None
        e = self.entries.get(name)
        if e:
            e["passwords"].update(pw)
        else:
            self.entries[name] = {"passwords": pw, "standins": {}, "at": time.time()}
        self._save()
        log.info("IPTV Boss queued the new login %s (a server sync is running); it plays through a stand-in until made", name)
        return name

    def set_standins(self, name, standins):
        e = self.entries.get(name)
        if e is None:
            return
        e["standins"] = {int(l): list(s) for l, s in standins.items()}
        self._save()

    def layouts_needed(self, name):
        e = self.entries.get(name)
        return sorted(set(e["passwords"].values())) if e else []

    def made(self, name):
        if self.entries.pop(name, None) is not None:
            self._checked.pop(name, None)
            self._save()
            log.info("IPTV Boss has made %s; its stand-in is no longer used", name)

    def names(self):
        return set(self.entries)

    # ---- a player's request ------------------------------------------------------

    def lookup(self, username, password):
        """(stand-in user, stand-in password) for this login, or None when it is not a queued login."""
        e = self.entries.get(username)
        if not e:
            return None
        if time.time() - float(e["at"]) >= KEEP_SECONDS:
            self.made(username)
            return None
        layout = e["passwords"].get(password)
        if layout is None:
            return None
        s = e["standins"].get(layout)
        return tuple(s) if s else None

    def due_for_check(self, username):
        last = self._checked.get(username, 0.0)
        return time.monotonic() - last >= RECHECK_SECONDS

    def checked(self, username):
        self._checked[username] = time.monotonic()


# ---- rewriting -------------------------------------------------------------------

def _param_re(name, value):
    variants = {re.escape(v) for v in (value, quote(value, safe=""), quote_plus(value))}
    return re.compile(r"(?<![^?&])(%s=)(?:%s)(?=&|$)" % (name, "|".join(sorted(variants))))


def to_standin(url, s):
    """IPTV Boss's address for this request, asked under the stand-in's login."""
    user, password, su, sp = s
    url = _param_re("username", user).sub(lambda m: m.group(1) + quote(su, safe=""), url)
    url = _param_re("password", password).sub(lambda m: m.group(1) + quote(sp, safe=""), url)
    for u, p in ((user, password), (quote(user, safe=""), quote(password, safe=""))):
        url = re.sub(r"/(live|movie|series|timeshift)/%s/%s/" % (re.escape(u), re.escape(p)),
                     lambda m: "/%s/%s/%s/" % (m.group(1), quote(su, safe=""), quote(sp, safe="")), url)
    return url


def form_to_standin(data, s):
    if not isinstance(data, (bytes, bytearray)):
        return data
    text = data.decode("utf-8", "replace")
    user, password, su, sp = s
    text = _param_re("username", user).sub(lambda m: m.group(1) + quote_plus(su), text)
    text = _param_re("password", password).sub(lambda m: m.group(1) + quote_plus(sp), text)
    return text.encode("utf-8")


def from_standin(body, s):
    """An answer from IPTV Boss with the stand-in's login put back to the customer's own."""
    if not body:
        return body
    user, password, su, sp = s
    out = body
    pairs = [
        ("/%s/%s/" % (su, sp), "/%s/%s/" % (user, password)),
        ("/%s/%s/" % (quote(su, safe=""), quote(sp, safe="")), "/%s/%s/" % (quote(user, safe=""), quote(password, safe=""))),
        ("username=%s&password=%s" % (quote(su, safe=""), quote(sp, safe="")),
         "username=%s&password=%s" % (quote(user, safe=""), quote(password, safe=""))),
        ("username=%s&password=%s" % (su, sp), "username=%s&password=%s" % (user, password)),
    ]
    for a, b in pairs:
        out = out.replace(a.encode("utf-8"), b.encode("utf-8"))
    for key, a, b in (("username", su, user), ("password", sp, password)):
        out = re.sub(rb'("%s"\s*:\s*")%s(")' % (key.encode(), re.escape(json.dumps(a)[1:-1].encode())),
                     lambda m: m.group(1) + json.dumps(b)[1:-1].encode() + m.group(2), out)
    return out
