"""Public, fixed-domain homepage diagnostic; no private data, mutation or SEO ranking claims."""
import argparse
import json
import urllib.request
import urllib.error
from html.parser import HTMLParser
from http.client import HTTPException
from urllib.parse import urljoin, urlsplit

HOSTS = {"proddyg.com", "www.proddyg.com"}
URL = "https://proddyg.com/"
LIMIT = 2_000_000


def blocks_indexing(content):
    return bool({"none", "noindex"}.intersection(content.lower().replace(",", " ").split()))


def header_noindex(values):
    """Look for generic or Googlebot restrictions, retaining per-field user-agent scope."""
    parameterized = {"max-snippet", "max-image-preview", "max-video-preview", "unavailable_after"}
    for value in values:
        applies = True
        for part in value.lower().split(","):
            prefix, colon, rule = part.strip().partition(":")
            if colon:
                if prefix.strip() in parameterized:
                    continue
                applies = prefix.strip() == "googlebot"
            else:
                rule = prefix
            if applies and blocks_indexing(rule):
                return True
    return False


def url_key(base, href):
    """Conservative HTTP URL comparison only. No target is fetched or logged."""
    if not href or "#" in href or "\\" in href or any(c.isspace() for c in href):
        raise ValueError("unsupported target")
    raw = urlsplit(href)
    if (raw.scheme or href.startswith("//")) and not raw.hostname:
        raise ValueError("missing host")
    p = urlsplit(urljoin(base, href))
    if p.scheme not in ("https", "http") or not p.hostname or p.username is not None:
        raise ValueError("unsupported URL")
    port = p.port if p.port is not None else (443 if p.scheme == "https" else 80)
    return p.scheme, p.hostname, port, p.path or "/", p.query


class Signals(HTMLParser):
    def __init__(self):
        super().__init__()
        self.title = False
        self.in_title = False
        self.description = False
        self.viewport = False
        self.canonical = False
        self.h1 = 0
        self.noindex = False
        self.lang = False
        self.base = None
        self.targets = []
        self.template_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag == "template":
            self.template_depth += 1
        if self.template_depth:
            return
        d = dict(attrs)
        if tag == "base" and "href" in d and self.base is None:
            self.base = (d["href"] or "").strip()
        if tag == "title": self.in_title = True
        if tag == "h1": self.h1 += 1
        if tag == "html": self.lang = bool(d.get("lang"))
        if tag == "meta":
            name = (d.get("name") or "").strip().lower()
            content = (d.get("content") or "").strip()
            if name == "description": self.description |= bool(content)
            if name == "viewport": self.viewport |= bool(content)
            if name in ("robots", "googlebot"):
                self.noindex |= blocks_indexing(content)
        if tag == "link" and "canonical" in (d.get("rel") or "").lower().split():
            target = (d.get("href") or "").strip()
            self.targets.append(target)
            self.canonical |= bool(target)

    def handle_endtag(self, tag):
        if self.template_depth:
            if tag == "template":
                self.template_depth -= 1
            return
        if tag == "title": self.in_title = False
    def handle_data(self, data):
        if not self.template_depth and self.in_title and data.strip(): self.title = True

    def canonical_status(self, final_url):
        if not self.targets:
            return "absent"
        try:
            base = urljoin(final_url, self.base or "")
            targets = {url_key(base, href) for href in self.targets}
            if len(targets) > 1:
                return "conflict"
            return "matches_final" if url_key("", final_url) in targets else "different"
        except ValueError:
            return "invalid"

    def result(self):
        return {k: getattr(self,k) for k in
                ("title","description","viewport","canonical","h1","noindex","lang")}


class SameSite(urllib.request.HTTPRedirectHandler):
    max_redirections = 4
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        p = urlsplit(newurl)
        if p.scheme != "https" or p.hostname not in HOSTS or p.username or p.password or p.port not in (None,443):
            raise ValueError("redirect outside HTTPS allowlist")
        return super().redirect_request(req,fp,code,msg,headers,newurl)


def audit():
    req=urllib.request.Request(URL,headers={"User-Agent":"CommandOS-public-audit/1", "Accept":"text/html"})
    try:
        with urllib.request.build_opener(SameSite()).open(req,timeout=15) as res:
            if res.status != 200:
                return {"status":"unverified","http_status":res.status,"reason":"unexpected_status"}
            if res.headers.get_content_type() != "text/html":
                return {"status":"unverified","reason":"non_html"}
            raw=res.read(LIMIT+1)
            if len(raw)>LIMIT:
                return {"status":"unverified","reason":"size_limit"}
            length = res.headers.get("Content-Length")
            if not raw.strip() or (length is not None and len(raw) != int(length)):
                return {"status":"unverified","reason":"incomplete_html"}
            parser=Signals()
            parser.feed(raw.decode(res.headers.get_content_charset() or "utf-8",errors="replace"))
            parser.close()
            return {"status":"observed","http_status":res.status,"signals":parser.result(),
                    "evidence":{"canonical_count":len(parser.targets),
                                "canonical_status":parser.canonical_status(res.geturl()),
                                "header_noindex":header_noindex(res.headers.get_all("X-Robots-Tag", []))},
                    "scope":"raw homepage HTML and response headers; not rendered or indexing proof"}
    except urllib.error.HTTPError as exc:
        return {"status":"unverified","http_status":exc.code,"reason":"http_error"}
    except (OSError, ValueError, LookupError, HTTPException) as exc:
        return {"status":"unverified","reason":type(exc).__name__}


if __name__=="__main__":
    print(json.dumps(audit(),sort_keys=True))
