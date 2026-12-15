"""Client for HOFOR Tastselv Service (prod.tastselvservice.dk)."""

from __future__ import annotations

import logging
import re
from datetime import date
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


class _TableText(HTMLParser):
    """Reads table rows and money-looking text lines of a page."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: str | None = None
        self._skip = 0
        self.text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = ""

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag in ("td", "th") and self._row is not None and self._cell is not None:
            self._row.append(" ".join(self._cell.split())[:60])
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if any(self._row):
                self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._skip:
            return
        if self._cell is not None:
            self._cell += data
        t = " ".join(data.split())
        if t and re.search(r"\d", t) and re.search(r"kr|,\d\d|\d{2}[-.]\d{2}", t):
            self.text.append(t[:80])


_BILLING_WORDS = re.compile(
    r"regning|faktura|invoice|betal|saldo|postering|konto|account|aconto|opg|bill",
    re.IGNORECASE,
)
_NEVER = re.compile(r"log\s*off|loggingoff|logout|logon|logoff|signout", re.IGNORECASE)


_DOC_ROW = re.compile(r"<tr class='DocRow'(.*?)</tr>", re.S)


def _cell(row: str, cls: str) -> str:
    m = re.search(r'class=["\']' + cls + r'["\']>(.*?)</td>', row, re.S)
    return " ".join(re.sub(r"<[^>]+>", " ", m.group(1)).split()) if m else ""


def parse_documents(html: str) -> list[dict]:
    """Rows of the bill list (Regninger)."""
    docs = []
    for m in _DOC_ROW.finditer(html):
        row = m.group(1)
        attr = dict(re.findall(r"data-(arcdocid|archivid|bdsdocid|doctype)='([^']*)'", row))
        docs.append(
            {
                "number": _cell(row, "DocNumber"),
                "due": _cell(row, "DueDate"),
                "kind": _cell(row, "DocType"),
                "amount": _cell(row, "Amount"),
                "status": _cell(row, "DocStatus"),
                "paid": _cell(row, "PayDate"),
                **{k: attr.get(k, "") for k in ("arcdocid", "archivid", "bdsdocid", "doctype")},
            }
        )
    return docs


def _pdf_string(raw: bytes) -> str:
    out = bytearray()
    i = 0
    while i < len(raw):
        c = raw[i]
        if c == 0x5C and i + 1 < len(raw):
            n = raw[i + 1]
            if 0x30 <= n <= 0x37:
                j = i + 1
                oct_ = b""
                while j < len(raw) and len(oct_) < 3 and 0x30 <= raw[j] <= 0x37:
                    oct_ += bytes([raw[j]])
                    j += 1
                out.append(int(oct_, 8) & 0xFF)
                i = j
                continue
            out.append({0x6E: 10, 0x72: 13, 0x74: 9}.get(n, n))
            i += 2
            continue
        out.append(c)
        i += 1
    return out.decode("cp1252", "replace")


def pdf_text(pdf: bytes) -> str:
    """Rough text of a simple PDF (enough to read amounts on a bill)."""
    import zlib

    parts: list[str] = []
    import base64

    for m in re.finditer(rb"stream\r?\n(.*?)\s*endstream", pdf, re.S):
        data = m.group(1)
        if data.endswith(b"~>"):
            try:
                data = base64.a85decode(data[:-2])
            except ValueError:
                pass
        try:
            data = zlib.decompress(data)
        except zlib.error:
            pass
        if b"Tj" not in data and b"TJ" not in data:
            continue
        line: list[str] = []
        for t in re.finditer(rb"\[(.*?)\]\s*TJ|\((.*?)(?<!\\)\)\s*Tj|<([0-9A-Fa-f]+)>\s*Tj|(T\*|Td|TD|Tm|ET)", data, re.S):
            if t.group(4):
                if line:
                    parts.append("".join(line))
                    line = []
            elif t.group(3):
                try:
                    line.append(bytes.fromhex(t.group(3).decode()).decode("cp1252", "replace"))
                except ValueError:
                    pass
            elif t.group(2) is not None:
                line.append(_pdf_string(t.group(2)))
            else:
                line.append("".join(_pdf_string(x) for x in re.findall(rb"\((.*?)(?<!\\)\)", t.group(1), re.S)))
        if line:
            parts.append("".join(line))
    return " | ".join(p.strip() for p in parts if p.strip())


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
        _LOGGER.debug(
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

    async def get_document(self, doc: dict) -> bytes:
        """The PDF of one bill."""
        url = (
            f"{BASE_URL}/Document/GetDocument?arcdocid={doc['arcdocid']}"
            f"&archivid={doc['archivid']}&bdsdocid={doc['bdsdocid']}&doctype={doc['doctype']}"
        )
        try:
            async with self._session.get(url, timeout=aiohttp.ClientTimeout(total=60)) as resp:
                return await resp.read()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HoforConnectionError(str(err)) from err

    async def billing_discovery(self) -> None:
        """Log where bills and payments live (one time, to build the reader)."""
        seen: set[str] = set()
        queue = ["/Profile"]
        pages = 0
        while queue and pages < 12:
            path = queue.pop(0)
            if path in seen or _NEVER.search(path):
                continue
            seen.add(path)
            pages += 1
            final, html = await self._get(path)
            if "/Account/" in final:
                _LOGGER.warning("HOFOR billing: %s sent to login, stopping", path)
                return
            p = _PageParser()
            t = _TableText()
            try:
                p.feed(html)
                t.feed(html)
            except Exception:  # noqa: BLE001
                pass
            links = [
                (h, txt)
                for h, txt in p.links
                if h.startswith("/") and not _NEVER.search(h) and not _NEVER.search(txt)
            ]
            _LOGGER.warning(
                "HOFOR billing page %s title=%r links=%s forms=%s rows=%s money=%s",
                urlparse(final).path,
                p.title.strip()[:60],
                links[:60],
                [f.get("action") for f in p.forms],
                t.rows[:40],
                t.text[:40],
            )
            if "/Document" in final:
                js = "\n".join(p.inline_js)
                _LOGGER.warning(
                    "HOFOR billing doc-links data=%s js_urls=%s ajax=%s selects=%s pdf_hrefs=%s",
                    sorted(p.data_attrs)[:30],
                    sorted(set(_URL_IN_JS.findall(js)))[:40],
                    sorted(set(_AJAX_HINT.findall(js)))[:20],
                    p.selects,
                    [h for h, _ in p.links if "pdf" in h.lower() or "Document/" in h][:20],
                )
                for m in sorted(set(re.findall(r'(?:href|onclick|data-[a-z-]+)="([^"]*(?:Pdf|PDF|pdf|Show|Get)[^"]*)"', html)))[:20]:
                    _LOGGER.warning("HOFOR billing doc-attr %s", m[:200])
                for doc in parse_documents(html):
                    if not doc["due"].endswith("2026") or not doc["arcdocid"]:
                        continue
                    pdf = await self.get_document(doc)
                    _LOGGER.warning(
                        "HOFOR billing pdf %s %s %s bytes=%s text=%s",
                        doc["number"], doc["kind"], doc["amount"], len(pdf),
                        pdf_text(pdf)[:6000],
                    )
            for h, txt in links:
                base = h.split("#")[0]
                if base and base not in seen and (
                    _BILLING_WORDS.search(h) or _BILLING_WORDS.search(txt)
                ):
                    if "GetDocumentsCsv" not in base:
                        queue.append(base)

    async def sso_forbrug(self) -> tuple[str, str]:
        """Sign on to hofor-forbrug.dk through Tastselv Service. Returns (url, html)."""
        _, red = await self._get("/Consumption/RedirectToHOFORForbrug")
        tok = re.search(r'name="SSOToken"[^>]*value="([^"]*)"', red) or re.search(
            r'value="([^"]*)"[^>]*name="SSOToken"', red
        )
        if not tok:
            raise HoforAuthError("no SSO token")
        try:
            async with self._session.post(
                "https://hofor-forbrug.dk/wp-json/usr/auth",
                data={"SSOToken": tok.group(1)},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                return str(resp.url), await resp.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HoforConnectionError(str(err)) from err

    async def forbrug_ajax(self, data: dict) -> dict | list | str:
        """POST to hofor-forbrug.dk admin-ajax.php."""
        try:
            async with self._session.post(
                "https://hofor-forbrug.dk/wp-admin/admin-ajax.php",
                data=data,
                headers={"X-Requested-With": "XMLHttpRequest"},
                timeout=aiohttp.ClientTimeout(total=120),
            ) as resp:
                text = await resp.text()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HoforConnectionError(str(err)) from err
        try:
            import json

            return json.loads(text)
        except ValueError:
            return text

    def forbrug_access_key(self) -> str | None:
        for c in self._session.cookie_jar:
            if c.key == "access_key" and "hofor-forbrug" in c["domain"]:
                from urllib.parse import unquote

                return unquote(c.value)
        return None

    async def forbrug_contracts(self) -> tuple[str, list[dict]]:
        """Sign on to hofor-forbrug.dk and return (access_key, contracts)."""
        await self.sso_forbrug()
        key = self.forbrug_access_key()
        if not key:
            raise HoforAuthError("no access key from hofor-forbrug.dk")
        cust = await self.forbrug_ajax(
            {"action": "get_customer_data_from_key", "access_key": key}
        )
        rows = cust.get("data") if isinstance(cust, dict) else None
        if not isinstance(rows, list):
            raise HoforConnectionError("unexpected customer data")
        contracts = [
            {
                "cid": r.get("ContractID"),
                "iid": r.get("InstallationNumber"),
                "meter": r.get("MeterNumber"),
                "type": r.get("ContractSupplyType"),
            }
            for r in rows
        ]
        return key, contracts

    async def forbrug_daily(
        self, key: str, contract: dict, start: date, end: date
    ) -> list[tuple[date, float, str]]:
        """Daily consumption rows (day, amount, unit) between start and end."""
        res = await self.forbrug_ajax(
            {
                "action": "get_csv_data",
                "iid": contract["iid"],
                "cid": contract["cid"],
                "access_key": key,
                "sdate": start.isoformat(),
                "edate": end.isoformat(),
            }
        )
        if not isinstance(res, dict) or res.get("status") != "success":
            raise HoforConnectionError("csv request failed")
        out: list[tuple[date, float, str]] = []
        lines = str(res.get("data") or "").splitlines()
        if not lines:
            return out
        header = [h.strip() for h in lines[0].lstrip("\ufeff").split(";")]
        try:
            i_date = header.index("Aflæsningsdato")
            i_val = header.index("Forbrug")
            i_unit = header.index("Måleenhed")
        except ValueError:
            i_date, i_val, i_unit = 0, len(header) - 2, len(header) - 1
        for line in lines[1:]:
            parts = line.split(";")
            if len(parts) <= max(i_date, i_val, i_unit):
                continue
            try:
                day = date.fromisoformat(parts[i_date].strip())
                val = float(parts[i_val].strip().replace(".", "").replace(",", "."))
            except ValueError:
                continue
            out.append((day, val, parts[i_unit].strip()))
        out.sort()
        return out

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
