"""Client for HOFOR Tastselv Service (prod.tastselvservice.dk)."""

from __future__ import annotations

import logging
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import aiohttp

from .const import BASE_URL, LOGIN_PATH

_LOGGER = logging.getLogger(__name__)
OTP_FIELD = "BusinessPartnerLogonModel.OTP"


class HoforAuthError(Exception):
    """Login was refused."""


class HoforConnectionError(Exception):
    """HOFOR could not be reached."""


class _PageParser(HTMLParser):
    """Collects the structure of a page, not its personal content."""

    def __init__(self) -> None:
        super().__init__()
        self.title = ""
        self._in_title = False
        self._in_a: str | None = None
        self._a_text = ""
        self._in_th = False
        self._th_text = ""
        self._in_script = False
        self.links: list[tuple[str, str]] = []
        self.forms: list[dict] = []
        self.scripts: list[str] = []
        self.inline_js: list[str] = []
        self.headers: list[str] = []
        self.data_attrs: set[str] = set()
        self.ids: list[str] = []
        self.selects: dict[str, list[str]] = {}
        self._sel: str | None = None
        self._opt: str | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        for k, v in a.items():
            if k.startswith("data-") and v and ("/" in v or "url" in k):
                self.data_attrs.add(f"{k}={v}")
        if tag == "title":
            self._in_title = True
        elif tag == "a" and a.get("href"):
            self._in_a = a["href"]
            self._a_text = ""
        elif tag == "form":
            self.forms.append(
                {"action": a.get("action"), "method": a.get("method"), "fields": []}
            )
        elif tag in ("input", "select", "textarea", "button") and self.forms:
            name = a.get("name") or a.get("id")
            if name:
                self.forms[-1]["fields"].append(f"{name}:{a.get('type', tag)}")
        elif tag == "script":
            if a.get("src"):
                self.scripts.append(a["src"])
            else:
                self._in_script = True
        elif tag == "th":
            self._in_th = True
            self._th_text = ""
        if tag == "select":
            self._sel = a.get("name") or a.get("id") or "?"
            self.selects[self._sel] = []
        elif tag == "option" and self._sel:
            self.selects[self._sel].append(str(a.get("value"))[:40])
        if tag in ("canvas", "table", "div", "section") and a.get("id"):
            self.ids.append(f"{tag}#{a['id']}")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag == "a" and self._in_a is not None:
            self.links.append((self._in_a, " ".join(self._a_text.split())[:60]))
            self._in_a = None
        elif tag == "th":
            self._in_th = False
            text = " ".join(self._th_text.split())
            if text:
                self.headers.append(text[:40])
        elif tag == "script":
            self._in_script = False
        elif tag == "select":
            self._sel = None

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if self._in_a is not None:
            self._a_text += data
        if self._in_th:
            self._th_text += data
        if self._in_script:
            self.inline_js.append(data)


_URL_IN_JS = re.compile(r"""["'](/[A-Za-z][A-Za-z0-9_\-/]*(?:\?[^"'\s]*)?)["']""")
_AJAX_HINT = re.compile(
    r"(?:url\s*:|\$\.(?:get|post|getJSON|ajax)\(|fetch\()\s*['\"]([^'\"]+)['\"]",
    re.IGNORECASE,
)


class HoforClient:
    """Logs in with customer number and BS number and reads pages."""

    def __init__(
        self, session: aiohttp.ClientSession, customer_number: str, bs_number: str
    ) -> None:
        self._session = session
        self._customer = str(customer_number).strip()
        self._bs = str(bs_number).strip()

    async def _get(self, path: str) -> tuple[str, str]:
        url = urljoin(BASE_URL, path)
        try:
            async with self._session.get(
                url, timeout=aiohttp.ClientTimeout(total=30)
            ) as resp:
                return str(resp.url), await resp.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HoforConnectionError(str(err)) from err

    async def _post(self, url: str, data: dict) -> tuple[str, str]:
        try:
            async with self._session.post(
                urljoin(BASE_URL, url),
                data=data,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                return str(resp.url), await resp.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HoforConnectionError(str(err)) from err

    @staticmethod
    def _log_structure(label: str, url: str, html: str) -> _PageParser:
        p = _PageParser()
        try:
            p.feed(html)
        except Exception:  # noqa: BLE001
            pass
        _LOGGER.warning(
            "HOFOR %s: final=%s title=%r forms=%s ids=%s",
            label,
            urlparse(url).path,
            p.title.strip()[:80],
            p.forms,
            p.ids[:40],
        )
        return p

    async def login_start(self) -> "OtpChallenge | None":
        """Send customer number and BS number.

        Returns an OtpChallenge when HOFOR asks for a code sent by mail,
        None when logged in directly. Raises HoforAuthError if refused.
        """
        await self._get(LOGIN_PATH + "?ReturnUrl=%2fProfile")
        data = {
            "BusinessPartnerLogonModel.BusinessPartnerId": self._customer,
            "BusinessPartnerLogonModel.ContractAccountId": self._bs,
        }
        final, body = await self._post(f"{LOGIN_PATH}?ReturnUrl=%2fProfile", data)
        self._log_structure("after login", final, body)
        if OTP_FIELD in body:
            hidden = dict(data)
            fp = _FormParser()
            try:
                fp.feed(body)
            except Exception:  # noqa: BLE001
                pass
            for form in fp.forms:
                names = [i.get("name") for i in form["inputs"]]
                if OTP_FIELD in names:
                    for i in form["inputs"]:
                        if (i.get("type") or "").lower() == "hidden" and i.get("name"):
                            hidden[i["name"]] = i.get("value") or ""
            return OtpChallenge(
                f"{BASE_URL}{LOGIN_PATH}?ReturnUrl=%2fProfile", hidden, OTP_FIELD, []
            )
        challenge = _find_challenge(final, body)
        if challenge:
            return challenge
        if "BusinessPartnerLogonModel" in body:
            raise HoforAuthError("login refused")
        return None

    async def submit_code(self, challenge: "OtpChallenge", code: str) -> None:
        """Send the code from the mail. Raises HoforAuthError if refused."""
        data = dict(challenge.hidden)
        for name in challenge.checkboxes:
            data[name] = "true"
        data[challenge.code_field] = code.strip()
        final, body = await self._post(challenge.action, data)
        self._log_structure("after code", final, body)
        if "BusinessPartnerLogonModel" in body or "/Account/LogOn" in final:
            raise HoforAuthError("code refused")

    async def is_logged_in(self) -> bool:
        """True if the stored session still opens the profile page."""
        final, body = await self._get("/Profile")
        return "/Account/" not in final and "BusinessPartnerLogonModel" not in body

    def export_cookies(self) -> list[dict]:
        return [
            {"name": c.key, "value": c.value, "domain": c["domain"], "path": c["path"]}
            for c in self._session.cookie_jar
        ]

    def import_cookies(self, cookies: list[dict]) -> None:
        from yarl import URL

        for c in cookies or []:
            self._session.cookie_jar.update_cookies(
                {c["name"]: c["value"]}, response_url=URL(BASE_URL)
            )

    async def keep_alive(self) -> bool:
        """Ping the site so the session does not time out. True if still logged in."""
        try:
            async with self._session.post(
                f"{BASE_URL}/Account/KeepAlive",
                headers={"X-Requested-With": "XMLHttpRequest"},
                timeout=aiohttp.ClientTimeout(total=30),
                allow_redirects=False,
            ) as resp:
                status = resp.status
                location = resp.headers.get("Location", "")
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HoforConnectionError(str(err)) from err
        if status in (301, 302, 303) and "LogOn" in location:
            return False
        return status < 400

    async def discover(self) -> None:
        """Log the structure of the consumption pages (no crawling of other pages)."""
        host = urlparse(BASE_URL).netloc
        queue = ["/Consumption"]
        seen: set[str] = set()
        js_seen: set[str] = set()
        while queue and len(seen) < 8:
            path = queue.pop(0)
            if path in seen:
                continue
            seen.add(path)
            final, html = await self._get(path)
            if "/Account/" in final:
                _LOGGER.warning("HOFOR discovery: %s sent us to %s", path, urlparse(final).path)
                return
            p = _PageParser()
            try:
                p.feed(html)
            except Exception:  # noqa: BLE001
                pass
            js_urls = set()
            snippets = []
            for chunk in p.inline_js:
                js_urls.update(_URL_IN_JS.findall(chunk))
                js_urls.update(_AJAX_HINT.findall(chunk))
                for m in re.finditer(r"(url\s*:|\$\.(?:get|post|ajax|getJSON)|Highcharts|Chart\(|series|categories)", chunk):
                    s = chunk[max(0, m.start() - 120): m.start() + 300]
                    snippets.append(re.sub(r"\d{5,}", "<n>", " ".join(s.split())))
            links = []
            for href, text in p.links:
                u = urlparse(urljoin(final, href))
                if u.netloc != host:
                    continue
                links.append(f"{u.path}{'?' + u.query if u.query else ''} [{text}]")
                if u.path.lower().startswith("/consumption") and u.path not in seen:
                    queue.append(u.path + ("?" + u.query if u.query else ""))
            _LOGGER.warning(
                "HOFOR consumption page=%s final=%s title=%r len=%s\n links=%s\n forms=%s\n"
                " selects=%s\n scripts=%s\n js_urls=%s\n th=%s\n ids=%s\n snippets=%s",
                path, urlparse(final).path, p.title.strip()[:80], len(html),
                sorted(set(links)), p.forms, p.selects, p.scripts, sorted(js_urls),
                p.headers[:40], p.ids[:80], snippets[:15],
            )
            for src in p.scripts:
                u = urlparse(urljoin(final, src))
                if u.netloc != host or src in js_seen:
                    continue
                if any(x in u.path.lower() for x in ("jquery", "bootstrap", "modernizr", "cookie", "idletimer", "validate", "are-you-sure")):
                    continue
                js_seen.add(src)
                _, js = await self._get(u.path + ("?" + u.query if u.query else ""))
                found = sorted(set(_URL_IN_JS.findall(js)) | set(_AJAX_HINT.findall(js)))
                _LOGGER.warning("HOFOR consumption script=%s len=%s urls=%s", u.path, len(js), found[:150])

class OtpChallenge:
    """A form asking for the code HOFOR sends by mail."""

    def __init__(self, action: str, hidden: dict, code_field: str, checkboxes: list):
        self.action = action
        self.hidden = hidden
        self.code_field = code_field
        self.checkboxes = checkboxes


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.forms.append({"action": a.get("action") or "", "inputs": []})
        elif tag == "input" and self.forms:
            self.forms[-1]["inputs"].append(a)


def _find_challenge(url: str, html: str) -> OtpChallenge | None:
    low = html.lower()
    if "/account/" not in url.lower() and not any(
        w in low for w in ("engangskode", "verifikationskode", "bekræftelseskode", "sikkerhedskode")
    ):
        return None
    p = _FormParser()
    try:
        p.feed(html)
    except Exception:  # noqa: BLE001
        return None
    for form in p.forms:
        hidden: dict = {}
        code_field = None
        checkboxes = []
        for i in form["inputs"]:
            name = i.get("name")
            if not name:
                continue
            itype = (i.get("type") or "text").lower()
            if itype == "hidden":
                hidden[name] = i.get("value") or ""
            elif itype == "checkbox":
                if any(k in name.lower() for k in ("remember", "husk", "trust", "device")):
                    checkboxes.append(name)
            elif itype in ("text", "number", "tel", "password") and "BusinessPartnerLogonModel" not in name:
                if code_field is None:
                    code_field = name
        if code_field and "search" not in code_field.lower():
            action = urljoin(url, form["action"] or url)
            return OtpChallenge(action, hidden, code_field, checkboxes)
    return None
