"""Client for HOFOR Tastselv Service (prod.tastselvservice.dk)."""

from __future__ import annotations

import logging
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import aiohttp

from .const import BASE_URL, LOGIN_PATH

_LOGGER = logging.getLogger(__name__)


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

    async def login(self) -> None:
        """Log in. Raises HoforAuthError if HOFOR refuses."""
        await self._get(LOGIN_PATH + "?ReturnUrl=%2fProfile")
        data = {
            "BusinessPartnerLogonModel.BusinessPartnerId": self._customer,
            "BusinessPartnerLogonModel.ContractAccountId": self._bs,
        }
        try:
            async with self._session.post(
                f"{BASE_URL}{LOGIN_PATH}?ReturnUrl=%2fProfile",
                data=data,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                final = str(resp.url)
                body = await resp.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HoforConnectionError(str(err)) from err
        if "/Account/LogOn" in final or "BusinessPartnerLogonModel" in body:
            raise HoforAuthError("login refused")

    async def discover(self, max_pages: int = 25) -> None:
        """Log the structure of the pages after login (links, forms, scripts).

        Only structure is logged: URLs, form field names, table headers and
        element ids. No text content of the pages.
        """
        host = urlparse(BASE_URL).netloc
        queue = ["/Profile"]
        seen: set[str] = set()
        js_seen: set[str] = set()
        while queue and len(seen) < max_pages:
            path = queue.pop(0)
            if path in seen:
                continue
            seen.add(path)
            try:
                final, html = await self._get(path)
            except HoforConnectionError as err:
                _LOGGER.warning("HOFOR discovery: %s failed: %s", path, err)
                continue
            p = _PageParser()
            try:
                p.feed(html)
            except Exception:  # noqa: BLE001
                pass
            js_urls = set()
            for chunk in p.inline_js:
                js_urls.update(_URL_IN_JS.findall(chunk))
                js_urls.update(_AJAX_HINT.findall(chunk))
            internal_links = []
            for href, text in p.links:
                u = urlparse(urljoin(final, href))
                if u.netloc == host and not href.startswith("javascript"):
                    internal_links.append(f"{u.path}{'?' + u.query if u.query else ''} [{text}]")
                    lp = u.path.lower()
                    if (
                        u.path not in seen
                        and "logoff" not in lp
                        and "logout" not in lp
                        and "move" not in lp
                        and "pay" not in lp
                        and "delete" not in lp
                    ):
                        queue.append(u.path)
            _LOGGER.warning(
                "HOFOR discovery page=%s final=%s title=%r len=%s\n links=%s\n forms=%s\n"
                " scripts=%s\n js_urls=%s\n data_attrs=%s\n th=%s\n ids=%s",
                path,
                urlparse(final).path,
                p.title.strip()[:80],
                len(html),
                sorted(set(internal_links)),
                p.forms,
                p.scripts,
                sorted(js_urls),
                sorted(p.data_attrs),
                p.headers[:40],
                p.ids[:60],
            )
            for src in p.scripts:
                u = urlparse(urljoin(final, src))
                if u.netloc != host or src in js_seen:
                    continue
                if any(x in u.path.lower() for x in ("jquery", "bootstrap", "modernizr", "cookie", "gtm")):
                    continue
                js_seen.add(src)
                try:
                    _, js = await self._get(u.path + ("?" + u.query if u.query else ""))
                except HoforConnectionError:
                    continue
                found = sorted(set(_URL_IN_JS.findall(js)) | set(_AJAX_HINT.findall(js)))
                _LOGGER.warning(
                    "HOFOR discovery script=%s len=%s urls=%s", u.path, len(js), found[:150]
                )
