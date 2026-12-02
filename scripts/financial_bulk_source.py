"""Verify the official OpenDART bulk catalogue before admitting packages."""
from html.parser import HTMLParser
from http.cookiejar import CookieJar
import json
import re
from urllib import error, parse, request

CATALOGUE = "https://opendart.fss.or.kr/disclosureinfo/fnltt/dwld/main.do"
CATALOGUE_LIST = "https://opendart.fss.or.kr/disclosureinfo/fnltt/dwld/list.do"


class BulkMaintenance(ValueError):
    pass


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


class OfficialRedirect(request.HTTPRedirectHandler):
    def __init__(self):
        self.count = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = parse.urlsplit(newurl)
        if target.scheme == "https" and target.netloc == "opendart.fss.or.kr" and target.path == "/notice.jsp":
            raise BulkMaintenance("OFFICIAL_BULK_MAINTENANCE")
        self.count += 1
        if self.count > 1 or target.scheme != "https" or target.netloc != "opendart.fss.or.kr" or not target.path.startswith("/disclosureinfo/fnltt/dwld/"):
            raise ValueError("OFFICIAL_CATALOGUE_REDIRECT_OUTSIDE_SCOPE")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def catalogue_page(url, opener):
    req = request.Request(url, headers={"Accept": "text/html", "User-Agent": "quant-marcap-runner/financial-archive"})
    with opener.open(req, timeout=25) as resp:
        b = resp.read(3 * 1024 * 1024 + 1)
        if len(b) > 3 * 1024 * 1024 or resp.status != 200:
            raise ValueError("CATALOGUE_LIMIT_OR_STATUS")
        text = b.decode(resp.headers.get_content_charset() or "utf-8", errors="strict")
    result = Catalogue()
    result.feed(text)
    result.close()
    if not any(value in text for value in ("일괄다운로드", "일괄 다운로드", "검색결과 테이블")):
        raise ValueError("OFFICIAL_CATALOGUE_SIGNATURE")
    return result


def main():
    redirects = OfficialRedirect()
    opener = request.build_opener(redirects, request.HTTPCookieProcessor(CookieJar()))
    started = 1
    result = {"official_packages_downloaded": 0}
    try:
        page = catalogue_page(CATALOGUE, opener)
        started += 1
        listed = catalogue_page(CATALOGUE_LIST, opener)
    except BulkMaintenance:
        result["bulk_status"] = "OFFICIAL_BULK_MAINTENANCE"
    except error.HTTPError as exc:
        result["bulk_status"] = "OFFICIAL_BULK_HTTP_" + str(exc.code)
    except (ValueError, OSError):
        result["bulk_status"] = "OFFICIAL_BULK_ACCESS_UNVERIFIED"
    else:
        result["bulk_status"] = "OFFICIAL_CATALOGUE_READ"
        result["routes"] = sorted(page.routes | page.links | listed.routes | listed.links)
        result["report_buttons"] = sorted(listed.period_scripts)[:14]
    result["bulk_catalogue_requests_started"] = started + redirects.count
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
