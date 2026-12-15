"""Public, fixed-domain homepage diagnostic; no private data, mutation or SEO ranking claims."""
import argparse
import json
import urllib.request
import urllib.error
from html.parser import HTMLParser
from urllib.parse import urlsplit

HOSTS = {"proddyg.com", "www.proddyg.com"}
URL = "https://proddyg.com/"
LIMIT = 2_000_000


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
    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        if tag == "title": self.in_title = True
        if tag == "h1": self.h1 += 1
        if tag == "html": self.lang = bool(d.get("lang"))
        if tag == "meta":
            name = (d.get("name") or "").lower()
            content = (d.get("content") or "").strip()
            if name == "description": self.description |= bool(content)
            if name == "viewport": self.viewport |= bool(content)
            if name in ("robots", "googlebot"):
                self.noindex |= "noindex" in content.lower().replace(",", " ").split()
        if tag == "link" and "canonical" in (d.get("rel") or "").lower().split():
            self.canonical |= bool(d.get("href"))
    def handle_endtag(self, tag):
        if tag == "title": self.in_title = False
    def handle_data(self, data):
        if self.in_title and data.strip(): self.title = True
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
            if res.headers.get_content_type() != "text/html":
                return {"status":"unverified","reason":"non_html"}
            raw=res.read(LIMIT+1)
            if len(raw)>LIMIT:
                return {"status":"unverified","reason":"size_limit"}
            parser=Signals()
            parser.feed(raw.decode(res.headers.get_content_charset() or "utf-8",errors="replace"))
            return {"status":"observed","http_status":res.status,"signals":parser.result(),
                    "scope":"raw homepage HTML; not rendered or indexing proof"}
    except urllib.error.HTTPError as exc:
        return {"status":"unverified","http_status":exc.code,"reason":"http_error"}
    except (OSError, ValueError, LookupError) as exc:
        return {"status":"unverified","reason":type(exc).__name__}


if __name__=="__main__":
    print(json.dumps(audit(),sort_keys=True))
