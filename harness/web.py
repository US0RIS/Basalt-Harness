"""Web research infrastructure: SSRF-guarded HTTP client, HTML/PDF extraction, pluggable search providers,
source metadata and credibility hints, prompt-injection flagging.

SSRF defenses: http/https only; hostnames resolved ONCE and every resolved address checked against private,
loopback, link-local, multicast, reserved, CGNAT and cloud-metadata ranges; the connection is pinned to the
vetted IP (no second DNS lookup, defeating DNS rebinding); redirects re-validated hop by hop; response size
and content-type capped; credentials never forwarded. Explicitly allow-listed hosts bypass the address check.
"""
from __future__ import annotations

import gzip
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
import urllib.parse
from dataclasses import dataclass, field
from html.parser import HTMLParser

BLOCKED_NETS = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24",
    "192.0.2.0/24", "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4",
    "240.0.0.0/4", "255.255.255.255/32", "::/128", "::1/128", "fc00::/7", "fe80::/10", "ff00::/8", "64:ff9b::/96",
    "2001:db8::/32")]
ALLOWED_TYPES = ("text/", "application/json", "application/xml", "application/xhtml", "application/pdf",
                 "application/rss", "application/atom")
INJECTION = re.compile(r"(?i)(ignore (all |any )?(previous|prior|above) (instructions|prompts)|disregard (the )?(system|previous)|"
                       r"you are now|new instructions:|system prompt|developer mode|do not tell the user|"
                       r"<\s*/?\s*(system|assistant|tool_call)\s*>|BEGIN (SYSTEM|INSTRUCTIONS))")


class FetchError(Exception):
    pass


def check_address(ip: str) -> str | None:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return f"unparseable address {ip}"
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    for net in BLOCKED_NETS:
        if addr.version == net.version and addr in net:
            return f"{ip} is in blocked range {net}"
    if not addr.is_global or (isinstance(addr, ipaddress.IPv6Address) and (addr.sixtofour or addr.teredo)):
        return f"{ip} is not an allowed globally routable address"
    return None


def resolve_safe(host: str, port: int, allow_hosts: list[str]) -> str:
    # Numeric-looking legacy IPv4 spellings have different meanings across
    # platform resolvers. Reject ambiguous spellings before any DNS lookup.
    if re.fullmatch(r"(?:0[xX][0-9a-fA-F]+|[0-9]+)(?:\.(?:0[xX][0-9a-fA-F]+|[0-9]+)){0,3}\.?", host):
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            raise FetchError("noncanonical numeric IPv4 hostname refused") from None
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise FetchError(f"DNS resolution failed for {host}: {e}") from None
    ips = sorted({i[4][0] for i in infos})
    if not ips:
        raise FetchError(f"DNS returned no addresses for {host}")
    allowed = host.lower() in {h.lower() for h in allow_hosts}
    for ip in ips:
        if allowed:
            addr = ipaddress.ip_address(ip)
            if addr.is_loopback and host.lower() in ("localhost", "127.0.0.1", "::1"):
                continue
            # Private services require an explicit literal IP, never a DNS exemption.
            try: literal = ipaddress.ip_address(host)
            except ValueError: literal = None
            if literal == addr and addr.is_private and not (addr.is_link_local or addr.is_unspecified or addr.is_reserved or addr.is_multicast):
                if addr not in ipaddress.ip_network("169.254.0.0/16") and str(addr) != "fd00:ec2::254":
                    continue
        why = check_address(ip)
        if why:
            raise FetchError(f"blocked (SSRF protection): {host} resolves to {why}")
    return ips[0]


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, ip, host, port, timeout, context):
        super().__init__(host, port, timeout=timeout, context=context)
        self._ip = ip

    def connect(self):
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _PinnedHTTP(http.client.HTTPConnection):
    def __init__(self, ip, host, port, timeout):
        super().__init__(host, port, timeout=timeout)
        self._ip = ip

    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


@dataclass
class Page:
    url: str
    final_url: str
    status: int
    content_type: str
    body: bytes
    fetched_at: float
    redirects: list = field(default_factory=list)


def safe_fetch(url: str, *, allow_hosts: list[str] | None = None, max_bytes: int = 5_000_000, timeout: float = 20,
               max_redirects: int = 5, method: str = "GET", body: bytes | None = None, headers: dict | None = None,
               user_agent: str = "BasaltHarness/0.2 (+local research agent)") -> Page:
    allow_hosts = allow_hosts or []
    redirects = []
    cur = url
    for _ in range(max_redirects + 1):
        u = urllib.parse.urlsplit(cur)
        if u.scheme not in ("http", "https"):
            raise FetchError(f"scheme {u.scheme!r} not allowed")
        if u.username or u.password:
            raise FetchError("URLs with embedded credentials are refused")
        host = u.hostname or ""
        if not host:
            raise FetchError("URL has no host")
        port = u.port or (443 if u.scheme == "https" else 80)
        ip = resolve_safe(host, port, allow_hosts)
        if u.scheme == "https":
            conn = _PinnedHTTPS(ip, host, port, timeout, ssl.create_default_context())
        else:
            conn = _PinnedHTTP(ip, host, port, timeout)
        path = urllib.parse.urlunsplit(("", "", u.path or "/", u.query, ""))
        hdrs = {"User-Agent": user_agent, "Accept": "text/html,application/xhtml+xml,application/json,text/plain,"
                "application/pdf;q=0.9,*/*;q=0.5", "Accept-Encoding": "gzip", **(headers or {})}
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.getheader("Location")
                resp.read(1024)
                conn.close()
                if not loc:
                    raise FetchError("redirect without Location")
                nxt = urllib.parse.urljoin(cur, loc)
                redirects.append(nxt)
                cur = nxt
                if resp.status == 303:
                    method, body = "GET", None
                continue
            ctype = (resp.getheader("Content-Type") or "").lower()
            if method == "GET" and ctype and not any(ctype.startswith(t) for t in ALLOWED_TYPES):
                conn.close()
                raise FetchError(f"content type {ctype!r} not allowed (downloads of binaries are refused)")
            clen = resp.getheader("Content-Length")
            if clen and clen.isdigit() and int(clen) > max_bytes:
                conn.close()
                raise FetchError(f"response too large ({clen} bytes > {max_bytes})")
            data = resp.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise FetchError(f"response exceeded {max_bytes} bytes")
            if (resp.getheader("Content-Encoding") or "").lower() == "gzip":
                data = gzip.decompress(data)[: max_bytes]
            conn.close()
            return Page(url, cur, resp.status, ctype, data, time.time(), redirects)
        except (OSError, http.client.HTTPException) as e:
            conn.close()
            raise FetchError(f"network error: {e}") from None
    raise FetchError("too many redirects")


# ------------------------------------------------------------------------------ extraction
class _Extractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "header", "form", "aside", "template", "iframe"}
    BLOCK = {"p", "div", "section", "article", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote",
             "table", "ul", "ol", "dd", "dt"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip, self.title, self.in_title = [], 0, "", False
        self.links, self.meta, self.hidden = [], {}, 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        style = (a.get("style") or "").replace(" ", "").lower()
        if tag in self.SKIP or "display:none" in style or "visibility:hidden" in style or a.get("hidden") is not None \
                or a.get("aria-hidden") == "true":
            self.skip += 1
            if tag not in self.SKIP:
                self.hidden += 1
            return
        if tag == "title":
            self.in_title = True
        if tag in ("h1", "h2", "h3", "h4"):
            self.out.append("\n\n" + "#" * int(tag[1]) + " ")
        elif tag in self.BLOCK:
            self.out.append("\n")
        if tag == "a" and a.get("href"):
            self.links.append(a["href"])
        if tag == "meta" and a.get("name") in ("description", "author", "date") or a.get("property") in (
                "og:title", "article:published_time", "og:site_name"):
            self.meta[a.get("name") or a.get("property")] = a.get("content", "")

    def handle_endtag(self, tag):
        if self.skip and (tag in self.SKIP or self.hidden):
            self.skip -= 1
            if tag not in self.SKIP and self.hidden:
                self.hidden -= 1
            return
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        elif not self.skip:
            self.out.append(data)


def html_to_text(raw: str) -> tuple[str, dict]:
    p = _Extractor()
    try:
        p.feed(raw)
    except Exception:
        pass
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(p.out))
    text = re.sub(r"\n\s*\n\s*(\n\s*)+", "\n\n", text).strip()
    return text, {"title": p.title.strip(), "links": p.links[:200], "meta": p.meta}


def extract(page: Page) -> tuple[str, dict]:
    ct = page.content_type
    if "pdf" in ct:
        try:
            from io import BytesIO

            from pypdf import PdfReader
        except ImportError:
            raise FetchError("PDF extraction needs `pip install pypdf`") from None
        r = PdfReader(BytesIO(page.body))
        return "\n\n".join(f"[page {i + 1}]\n{p.extract_text() or ''}" for i, p in enumerate(r.pages)), {"type": "pdf"}
    raw = page.body.decode(_charset(ct) or "utf-8", errors="replace")
    if "html" in ct or raw.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
        text, meta = html_to_text(raw)
        return text, {"type": "html", **meta}
    if "json" in ct:
        try:
            return json.dumps(json.loads(raw), indent=1)[:2_000_000], {"type": "json"}
        except json.JSONDecodeError:
            pass
    return raw, {"type": "text"}


def _charset(ct: str) -> str | None:
    m = re.search(r"charset=([\w-]+)", ct)
    return m.group(1) if m else None


def injection_flags(text: str) -> list[str]:
    return sorted({m.group(0)[:60] for m in INJECTION.finditer(text)})[:10]


PRIMARY = re.compile(r"(\.gov(\.[a-z]{2})?|\.edu|\.ac\.[a-z]{2}|\.int|\.mil|who\.int|nih\.gov|arxiv\.org|doi\.org|nature\.com|"
                     r"science\.org|ieee\.org|acm\.org|python\.org|docs\.|developer\.|w3\.org|ietf\.org|rfc-editor\.org|"
                     r"github\.com)$")
LOW = re.compile(r"(blogspot|medium\.com|quora\.com|pinterest|answers\.|forum|reddit\.com|tiktok|facebook\.com|x\.com|twitter\.com)")


def credibility(url: str) -> dict:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if PRIMARY.search(host):
        tier = "primary/official"
    elif LOW.search(host):
        tier = "user-generated"
    else:
        tier = "secondary"
    return {"host": host, "tier": tier, "note": "heuristic by domain only; judge content on its merits"}


# ------------------------------------------------------------------------------ search providers
class SearchProvider:
    name = "none"

    def search(self, query: str, n: int = 8) -> list[dict]:
        raise FetchError("no search provider configured (set web.search_provider to searxng or brave)")


class SearxSearch(SearchProvider):
    name = "searxng"

    def __init__(self, base: str, allow_hosts: list[str]):
        self.base, self.allow = base.rstrip("/"), allow_hosts

    def search(self, query, n=8):
        host = urllib.parse.urlsplit(self.base).hostname or ""
        p = safe_fetch(f"{self.base}/search?" + urllib.parse.urlencode({"q": query, "format": "json"}),
                       allow_hosts=self.allow + [host])
        data = json.loads(p.body)
        return [{"title": r.get("title", ""), "url": r.get("url", ""), "snippet": r.get("content", ""),
                 "engine": ",".join(r.get("engines", [])), "published": r.get("publishedDate")}
                for r in data.get("results", [])[:n]]


class BraveSearch(SearchProvider):
    name = "brave"

    def __init__(self, key: str):
        self.key = key

    def search(self, query, n=8):
        p = safe_fetch("https://api.search.brave.com/res/v1/web/search?" + urllib.parse.urlencode({"q": query, "count": n}),
                       headers={"X-Subscription-Token": self.key, "Accept": "application/json"})
        data = json.loads(p.body)
        return [{"title": r.get("title", ""), "url": r.get("url", ""), "snippet": r.get("description", ""),
                 "published": r.get("age")} for r in (data.get("web") or {}).get("results", [])[:n]]


def make_search(cfg) -> SearchProvider:
    w = cfg.web or {}
    if w.get("search_provider") == "searxng":
        return SearxSearch(w.get("searxng_url", "http://127.0.0.1:8888"), w.get("allow_hosts", []))
    if w.get("search_provider") == "brave" and w.get("brave_api_key"):
        return BraveSearch(w["brave_api_key"])
    return SearchProvider()
