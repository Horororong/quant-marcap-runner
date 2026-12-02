"""Verify the official OpenDART bulk catalogue before admitting packages."""
from html.parser import HTMLParser
import json
import re
from urllib import request

from bounded_official_evidence import NoRedirect

CATALOGUE = "https://opendart.fss.or.kr/disclosureinfo/fnltt/dwld/main.do"


class Catalogue(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms = set()
        self.period_scripts = set()
        self.routes = set()
        self.links = set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        action = attrs.get("action") or attrs.get("src") or attrs.get("href") or ""
        if re.fullmatch(r"/[a-zA-Z0-9_/-]+\.(?:do|js|zip)", action):
            if "fnltt" in action or "download" in action.lower():
                self.links.add(action)
        if tag == "form":
            self.forms.add((attrs.get("name") or attrs.get("id") or "", action.split("?")[0]))
        onclick = attrs.get("onclick") or ""
        match = re.fullmatch(r"(?:javascript:)?\s*([a-zA-Z_][a-zA-Z0-9_]+)\s*\((.+)\)\s*;?(?:\s*return false;?)?", onclick)
        if match and re.search(r"[\x27\x22](?:FY|Q1|Q2|Q3|H1)[\x27\x22]", match[2]):
            # Report only numeric dates, report tokens, and simple package names.
            args = re.findall(r"[\x27\x22]([a-zA-Z0-9_.-]{1,100})[\x27\x22]", match[2])
            self.period_scripts.add((match[1], tuple(args)))

    def handle_data(self, text):
        self.routes.update(re.findall(r"""["'](/[A-Za-z0-9_/-]*(?:fnltt|download)[A-Za-z0-9_/-]*\.do)["']""", text))


def catalogue_page():
    req = request.Request(CATALOGUE, headers={"Accept": "text/html", "User-Agent": "quant-marcap-runner/financial-archive"})
    with request.build_opener(NoRedirect()).open(req, timeout=30) as resp:
        b = resp.read(3 * 1024 * 1024 + 1)
        if len(b) > 3 * 1024 * 1024 or resp.status != 200:
            raise ValueError("CATALOGUE_LIMIT_OR_STATUS")
        text = b.decode(resp.headers.get_content_charset() or "utf-8", errors="strict")
    result = Catalogue()
    result.feed(text)
    result.close()
    if "일괄다운로드" not in text and "일괄 다운로드" not in text:
        raise ValueError("OFFICIAL_CATALOGUE_SIGNATURE")
    return result


if __name__ == "__main__":
    page = catalogue_page()
    print(json.dumps({"status":"OFFICIAL_CATALOGUE_READ", "http":1, "forms":sorted(page.forms),
                      "routes":sorted(page.routes | page.links), "report_buttons":sorted(page.period_scripts)[:14]}))
