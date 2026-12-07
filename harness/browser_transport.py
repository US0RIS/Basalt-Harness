"""Read-only pinned HTTP transport for explicitly enabled browser rendering.
Chromium never receives permission to open a routed HTTP connection itself. This is
NOT an OS-level browser sandbox; trusted operator opt-in remains mandatory.
"""
from __future__ import annotations
import ssl
import urllib.parse
from .web import resolve_safe, _PinnedHTTP, _PinnedHTTPS, FetchError


def fetch_resource(url, method, headers, allow_hosts, timeout=10, max_bytes=8_000_000):
    u = urllib.parse.urlsplit(url)
    if method not in ('GET', 'HEAD') or u.scheme not in ('http', 'https') or not u.hostname or u.username or u.password:
        raise FetchError('browser transport permits credential-free HTTP(S) GET/HEAD only')
    port = u.port or (443 if u.scheme == 'https' else 80)
    ip = resolve_safe(u.hostname, port, allow_hosts)
    conn = (_PinnedHTTPS(ip, u.hostname, port, timeout, ssl.create_default_context()) if u.scheme == 'https'
            else _PinnedHTTP(ip, u.hostname, port, timeout))
    path = urllib.parse.urlunsplit(('', '', u.path or '/', u.query, ''))
    # No Cookie, Authorization, Referer, Origin, proxy credentials or arbitrary headers.
    safe = {k: v for k, v in headers.items() if k.lower() in ('accept', 'accept-language', 'user-agent')}
    safe['Accept-Encoding'] = 'identity'
    try:
        conn.request(method, path, headers=safe)
        response = conn.getresponse()
        data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise FetchError('browser resource exceeds byte limit')
        if response.getheader('Content-Encoding', 'identity').lower() != 'identity':
            raise FetchError('unexpected compressed response')
        # Redirects are fulfilled, not followed: each new URL must be independently routed.
        omit = {'connection', 'transfer-encoding', 'content-length', 'set-cookie', 'proxy-authenticate',
                'www-authenticate', 'content-disposition', 'alt-svc', 'refresh', 'report-to', 'nel'}
        return response.status, {k: v for k, v in response.getheaders() if k.lower() not in omit}, data
    finally:
        conn.close()
