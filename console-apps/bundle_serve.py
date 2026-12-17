"""Serving a hand-placed WebAssembly bundle (Flectar Mail, Rusty Teams).

The bundle lives in a state folder that somebody copies files into, so nothing
here knows its content in advance. What this module adds on top of
web.FileResponse:

* a version, derived from the name, mtime and size of every file in the folder
  (never from reading them: the wasm is 55 MB), computed again only when one of
  those changes;
* index.html is served at its normal URL with `no-cache` and strong validators,
  and every reference in it to another file of the bundle is rewritten to the
  versioned URL /<prefix>/v/<version>/<file>;
* a versioned URL is `immutable`, because the version is in the URL: a changed
  bundle has a new version and so new URLs. A request for any other version is
  a 404, so an old page can never be handed new bytes under an old URL;
* a .br or .gz sibling is served when the browser accepts that encoding (q=0
  counts as not accepted), always with `Vary: Accept-Encoding` and the type of
  the file it stands for.
"""
import hashlib
import re
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path

from aiohttp import web

IMMUTABLE = "private, max-age=31536000, immutable"
REVALIDATE = "no-cache"
VARIANTS = ((".br", "br"), (".gz", "gzip"))
_VERSIONS = {}   # str(directory) -> (signature, version)


def _signature(directory, names):
    parts = []
    for name in sorted(names):
        for suffix in ("", *(ext for ext, _ in VARIANTS)):
            try:
                st = (directory / (name + suffix)).stat()
            except OSError:
                continue
            parts.append((name + suffix, st.st_mtime_ns, st.st_size))
    return tuple(parts)


def bundle_version(directory, names):
    """Twelve hex digits that change whenever a file of the bundle does, or None
    while there is no index.html."""
    directory = Path(directory)
    signature = _signature(directory, names)
    if not any(entry[0] == "index.html" for entry in signature):
        return None
    cached = _VERSIONS.get(str(directory))
    if cached and cached[0] == signature:
        return cached[1]
    version = hashlib.sha256(repr(signature).encode()).hexdigest()[:12]
    _VERSIONS[str(directory)] = (signature, version)
    return version


def bundle_mtime(directory, names):
    """The newest modification time among the bundle's files: index.html is rewritten from the
    others, so it changes whenever any of them does."""
    return max((entry[1] for entry in _signature(Path(directory), names)), default=0) / 1e9


def accepted_encodings(header):
    """The content codings an Accept-Encoding header allows (q above 0)."""
    out = set()
    for item in (header or "").lower().split(","):
        token, _, params = item.partition(";")
        token = token.strip()
        quality = 1.0
        for param in params.split(";"):
            key, _, value = param.partition("=")
            if key.strip() == "q":
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0.0
        if token and quality > 0:
            out.add(token)
    return out


def pick_variant(path, accept_encoding):
    """(file to send, content coding or None)."""
    if not path.name.endswith(".gz"):
        allowed = accepted_encodings(accept_encoding)
        for suffix, coding in VARIANTS:
            if coding in allowed or (coding == "gzip" and "x-gzip" in allowed):
                sibling = path.with_name(path.name + suffix)
                if sibling.is_file():
                    return sibling, coding
    return path, None


class _ChosenFile(web.FileResponse):
    """A FileResponse that sends exactly the file it was given. The stock one looks for a
    .br or .gz sibling by a plain substring test of Accept-Encoding, which would hand a
    br-coded body to "br;q=0"; the choice is made in pick_variant instead."""

    def _get_file_path_stat_encoding(self, accept_encoding):
        st = self._path.stat()
        return self._path, st, None


def file_response(request, path, content_type, cache_control):
    target, coding = pick_variant(path, request.headers.get("Accept-Encoding"))
    headers = {"Cache-Control": cache_control, "Content-Type": content_type, "Vary": "Accept-Encoding",
               "X-Content-Type-Options": "nosniff"}
    if coding:
        headers["Content-Encoding"] = coding
    return _ChosenFile(target, headers=headers)


def versioned_references(text, prefix, names, version):
    """`text` with every quoted reference to a file of the bundle (as "name",
    "./name" or "/prefix/name") pointing at /prefix/v/version/name."""
    for name in names:
        if name == "index.html":
            continue
        pattern = re.compile(r"""(?P<open>["'`(])(?:\./|/%s/)?%s(?P<close>["'`)?#])""" % (re.escape(prefix.strip("/")), re.escape(name)))
        text = pattern.sub(lambda m: "%s/%s/v/%s/%s%s" % (m["open"], prefix.strip("/"), version, name, m["close"]), text)
    return text


def _not_modified(request, etag, mtime):
    match = request.headers.get("If-None-Match")
    if match is not None:
        return match.strip() == "*" or etag in [part.strip().removeprefix("W/") for part in match.split(",")]
    since = request.headers.get("If-Modified-Since")
    if since:
        try:
            return int(mtime) <= int(parsedate_to_datetime(since).timestamp())
        except (TypeError, ValueError):
            return False
    return False


def index_response(request, path, version, prefix, names):
    """index.html with its references versioned. no-cache with strong
    validators: a revalidation costs one 304."""
    mtime = bundle_mtime(path.parent, names)
    etag = '"%s-index"' % version
    headers = {"Cache-Control": REVALIDATE, "Content-Type": "text/html; charset=utf-8", "ETag": etag,
               "Last-Modified": formatdate(mtime, usegmt=True), "X-Content-Type-Options": "nosniff"}
    if _not_modified(request, etag, mtime):
        return web.Response(status=304, headers={key: headers[key] for key in ("Cache-Control", "ETag", "Last-Modified")})
    text = path.read_text(encoding="utf-8", errors="surrogateescape")
    body = versioned_references(text, prefix, names, version).encode("utf-8", errors="surrogateescape")
    return web.Response(body=body, headers=headers)


def serve(request, directory, name, content_types, prefix):
    """The unversioned URL /<prefix>/<name>: index.html rewritten, anything else
    revalidated on every load."""
    path = Path(directory) / name
    if name not in content_types or not path.is_file():
        return web.Response(status=404, text="Not found")
    version = bundle_version(directory, content_types)
    if name == "index.html" and version:
        return index_response(request, path, version, prefix, content_types)
    return file_response(request, path, content_types[name], REVALIDATE)


def serve_versioned(request, directory, version, name, content_types):
    """/<prefix>/v/<version>/<name>: immutable, and only for the current version."""
    path = Path(directory) / name
    if name == "index.html" or name not in content_types or not path.is_file():
        return web.Response(status=404, text="Not found")
    if version != bundle_version(directory, content_types):
        return web.Response(status=404, text="That version of the bundle is gone", headers={"Cache-Control": "no-store"})
    return file_response(request, path, content_types[name], IMMUTABLE)
