"""Inspect the official bulk form contract without downloading any ZIP."""
from html.parser import HTMLParser
from http.cookiejar import CookieJar
import json
import re
from urllib import request

from financial_bulk_source import CATALOGUE, CATALOGUE_LIST, OfficialRedirect

class FormProbe(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms = []
        self.script_urls = set()
        self.current = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.current = {k:attrs[k] for k in ("action","name","id","method") if k in attrs}
            self.current["fields"] = []
            self.forms.append(self.current)
        elif tag == "script":
            url = attrs.get("src", "")
            if url.startswith("/") and ("dart" in url.lower() or "download" in url.lower()):
                self.script_urls.add(url.split("?")[0])
        elif tag == "input" and self.current is not None:
            self.current["fields"].append(attrs.get("name", ""))

    def handle_endtag(self, tag):
        if tag == "form":
            self.current = None


opener = request.build_opener(OfficialRedirect(), request.HTTPCookieProcessor(CookieJar()))
for url in (CATALOGUE, CATALOGUE_LIST):
    with opener.open(request.Request(url, headers={"User-Agent":"quant-marcap-runner/financial-archive"}), timeout=20) as resp:
        text = resp.read(3145728).decode(resp.headers.get_content_charset() or "utf-8")
    p = FormProbe()
    p.feed(text)
    fn = re.search(r"function\s+download_ext002\s*\([^)]*\)\s*\{[^<]{0,2600}", text)
    snippet = []
    if fn:
        for line in fn.group(0).splitlines()[:22]:
            if re.search(r"download_ext002|action|attr\(|\.val\(|\.submit\(|\.href|fileName|\.do", line, re.I) and not re.search(r"csrf|auth|session|token|secret", line, re.I):
                snippet.append(line.strip()[:250])
    print(json.dumps({"forms":[f for f in p.forms if f.get("action","").startswith("/") and "download" in str(f).lower()],
                      "scripts":sorted(p.script_urls),"function_lines":snippet},ensure_ascii=True))
