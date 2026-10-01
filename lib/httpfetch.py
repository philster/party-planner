"""HTTP fetching for the extractors: plain curl by default, curl_cffi when a
site fingerprints the TLS handshake (e.g. Splashthat behind DataDome) or when
plain curl is answered with a block status (see BLOCK_STATUSES).

  from httpfetch import fetch, FetchError

Redirects are followed here rather than by curl, because every hop has to clear
`urlguard` — otherwise a public URL redirecting to `http://169.254.169.254/`
walks straight past the check on the original URL. curl is invoked with the
validated address pinned via `--resolve`, with a protocol allowlist, a response
size cap, and `--` before the URL.
"""
import os
import re
import subprocess
import tempfile
from urllib.parse import urljoin

import urlguard

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

MAX_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5

BLOCK_STATUSES = frozenset({403, 429, 503})
IMPERSONATE_TARGET = "chrome"

_STATUS_RE = re.compile(r"^HTTP/[\d.]+\s+(\d{3})", re.M)
_LOCATION_RE = re.compile(r"^Location:[ \t]*(\S+)", re.I | re.M)


class FetchError(RuntimeError):
    pass


class FetchBlocked(FetchError):
    """The site answered with a block status (403/429/503), typically a bot
    check rather than a missing page. Callers can hand the URL to a fetcher
    with a different network path instead of reporting a parse failure."""


class FetchRefused(FetchError):
    """The URL is one policy forbids, not one that merely failed.

    Kept distinct so callers do not treat it as a transport hiccup and retry by
    some other route -- a fallback that says "fetch this another way" would hand
    back exactly the local file or internal address the guard just refused."""


def _final_header_block(headers):
    blocks = [b for b in re.split(r"\r?\n\r?\n", headers or "")
              if b.strip().upper().startswith("HTTP/")]
    return blocks[-1] if blocks else (headers or "")


def _status_code(headers):
    """The status of the final header block, or None when unparseable."""
    match = _STATUS_RE.search(_final_header_block(headers))
    return int(match.group(1)) if match else None


def _redirect_target(headers):
    """The Location of the final header block, when it is a redirect."""
    status = _status_code(headers)
    location = _LOCATION_RE.search(_final_header_block(headers))
    if status and 300 <= status < 400 and location:
        return location.group(1)
    return None


def _raise_for_status(status):
    """Block statuses raise FetchBlocked; any other non-2xx raises FetchError."""
    if status is None or 200 <= status < 300:
        return
    if status in BLOCK_STATUSES:
        raise FetchBlocked("HTTP %d (blocked)" % status)
    raise FetchError("HTTP %d" % status)


def _curl(url, host, port, addr, timeout):
    """One hop. Returns (body, redirect_target); exactly one is meaningful."""
    with tempfile.TemporaryDirectory(prefix="partyplanner-") as tmp:
        headers_path = os.path.join(tmp, "headers")
        proc = subprocess.run(
            ["curl", "-sS", "--compressed", "--max-time", str(timeout),
             "--retry", "2", "--retry-delay", "1",
             "--proto", "=http,https",          # no file:/gopher:/dict: ever
             "--max-filesize", str(MAX_BYTES),
             "--resolve", urlguard.curl_resolve_arg(host, port, addr),
             "-A", UA, "-H", "Accept-Language: en-US,en;q=0.9",
             "-D", headers_path, "--", url],
            capture_output=True, text=True,
        )
        try:
            headers = open(headers_path, encoding="utf-8", errors="replace").read()
        except OSError:
            headers = ""

    if proc.returncode != 0:
        detail = (proc.stderr or "").strip()[:300] or "curl failed (exit %d)" % proc.returncode
        raise FetchError(detail)
    target = _redirect_target(headers)
    if target:
        return None, target
    _raise_for_status(_status_code(headers))
    if not proc.stdout.strip():
        raise FetchError("empty response")
    return proc.stdout, None


def _cffi(url, impersonate, timeout):
    """One hop through curl_cffi. No address pinning is available here, so the
    per-hop urlguard check is the only protection — acceptable because this
    path is only taken for Splashthat and for hosts that already answered plain
    curl with a block status."""
    try:
        from curl_cffi import requests as creq
    except ImportError:
        raise FetchError("curl_cffi required for this site (pip install curl-cffi)")
    try:
        resp = creq.get(url, impersonate=impersonate, timeout=timeout,
                        allow_redirects=False,
                        headers={"Accept-Language": "en-US,en;q=0.9"})
    except Exception as err:
        raise FetchError("request failed: %s" % str(err)[:300])
    if 300 <= resp.status_code < 400:
        target = resp.headers.get("location")
        if target:
            return None, target
    try:
        _raise_for_status(resp.status_code)
    except FetchBlocked as err:
        raise FetchBlocked("%s — try a newer impersonate target" % err)
    if len(resp.content or b"") > MAX_BYTES:
        raise FetchError("response exceeds %d bytes" % MAX_BYTES)
    return resp.text, None


def fetch(url, impersonate=None, timeout=30):
    """Return the page text. With `impersonate` set (e.g. "chrome"), use
    curl_cffi to pass a passive browser-fingerprint check; otherwise plain curl.
    A hop that plain curl gets a block status for is retried once with
    curl_cffi impersonating a browser, and later hops keep that fetcher.
    Every hop is validated before it is requested."""
    seen = []
    for _ in range(MAX_REDIRECTS + 1):
        try:
            host, port, addrs = urlguard.resolve(url)
        except urlguard.UrlNotAllowed as err:
            raise FetchRefused("refusing to fetch %s: %s" % (url[:200], err))
        seen.append(url)

        if impersonate:
            body, target = _cffi(url, impersonate, timeout)
        else:
            try:
                body, target = _curl(url, host, port, addrs[0], timeout)
            except FetchBlocked as blocked:
                impersonate = IMPERSONATE_TARGET
                try:
                    body, target = _cffi(url, impersonate, timeout)
                except FetchError as err:
                    raise FetchBlocked("%s; retry as %s failed: %s"
                                       % (blocked, impersonate, err))
        if target is None:
            return body

        url = urljoin(url, target)
        if url in seen:
            raise FetchError("redirect loop at %s" % url[:200])
    raise FetchError("more than %d redirects" % MAX_REDIRECTS)
