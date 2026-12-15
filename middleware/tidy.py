"""Small mistakes in what players send, put right before anything else looks at the request.

* A space before or after the username or password. Phone keyboards add one after a word, and the
  app then says it cannot load channels because "name " is not "name". Trimmed in the query, in a
  form body, and in stream links (/live/name /pass/123.ts).
* A doubled slash. An address typed with a trailing slash makes some apps (APTV) ask for
  "//player_api.php", which IPTV Boss does not know.
"""
import re
from urllib.parse import quote, unquote, unquote_plus

LOGIN_KEYS = ("username", "password")
STREAM_PREFIXES = ("live", "movie", "series", "timeshift")
_SLASHES = re.compile(r"/{2,}")


def _trim_pairs(raw):
    """Trim the login values in a query string or form body; everything else stays byte for byte."""
    if not raw:
        return raw
    parts = raw.split("&")
    changed = False
    for i, part in enumerate(parts):
        key, eq, value = part.partition("=")
        if not eq or unquote_plus(key) not in LOGIN_KEYS:
            continue
        text = unquote_plus(value)
        if text != text.strip():
            parts[i] = key + "=" + quote(text.strip(), safe="")
            changed = True
    return "&".join(parts) if changed else raw


def tidy_path(raw_path):
    """The path with doubled slashes merged and spaces trimmed from a stream link's login."""
    path = _SLASHES.sub("/", raw_path)
    segments = path.split("/")
    # ["", "live", user, pass, ...]
    if len(segments) > 4 and segments[1] in STREAM_PREFIXES:
        for i in (2, 3):
            text = unquote(segments[i])
            if text != text.strip():
                segments[i] = quote(text.strip(), safe="")
        path = "/".join(segments)
    return path


def tidy_query(raw_query):
    return _trim_pairs(raw_query)


def tidy_form(body):
    """A form body with its login values trimmed, or the same bytes when nothing needed trimming."""
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return body
    tidied = _trim_pairs(text)
    return body if tidied == text else tidied.encode("utf-8")
