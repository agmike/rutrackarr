"""RuTracker operations: login (with captcha), session check, search, torrent download."""

import re
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from rutrackarr.rutracker import parse
from rutrackarr.rutracker.errors import (
    CaptchaRequiredError,
    LoginFailedError,
    NotConfiguredError,
    RuTrackerError,
    UnexpectedPageError,
)
from rutrackarr.rutracker.http import RuTrackerHttp
from rutrackarr.rutracker.parse import PageKind
from rutrackarr.rutracker.store import SessionStore

LOGIN = "forum/login.php"
SEARCH = "forum/tracker.php"
DOWNLOAD = "forum/dl.php"
TOPIC = "forum/viewtopic.php"
CAPTCHA_TTL = 600


@dataclass
class LoginResult:
    status: str  # "ok" | "captcha"
    username: str | None = None
    captcha_id: str | None = None


# RuTracker finds nothing at all for a longer search term (91 characters found the topic, 101
# found nothing), so a long title is cut to its first words: still a prefix of the title.
MAX_TERM = 90


def search_term(query: str) -> str:
    """RuTracker search: anything that isn't a letter/digit becomes the % wildcard; a term
    longer than MAX_TERM is cut after its last whole word that fits."""
    term = re.sub(r"[^0-9A-Za-zА-Яа-яЁё]+", "%", query.strip()).strip("%")
    if len(term) <= MAX_TERM:
        return term
    cut = term.rfind("%", 0, MAX_TERM + 1)
    return term[:cut] if cut > 0 else term[:MAX_TERM]


class RuTrackerClient:
    last_forums: list[parse.Forum] = []  # noqa: RUF012 — the section list from the last search page

    def __init__(self, http: RuTrackerHttp, store: SessionStore, credentials) -> None:  # type: ignore[no-untyped-def]
        self._http = http
        self._store = store
        self._credentials = credentials  # () -> (username, password)
        self._captchas: dict[str, tuple[float, parse.CaptchaChallenge]] = {}

    # --- captcha ---------------------------------------------------------------
    def _remember(self, ch: parse.CaptchaChallenge) -> str:
        now = time.monotonic()
        self._captchas = {k: v for k, v in self._captchas.items() if now - v[0] < CAPTCHA_TTL}
        cid = secrets.token_urlsafe(12)
        self._captchas[cid] = (now, ch)
        return cid

    def captcha(self, cid: str) -> parse.CaptchaChallenge | None:
        entry = self._captchas.get(cid)
        return entry[1] if entry and time.monotonic() - entry[0] < CAPTCHA_TTL else None

    async def captcha_image(self, cid: str) -> tuple[bytes, str]:
        ch = self.captcha(cid)
        if ch is None:
            raise RuTrackerError("Captcha expired — start the login again")
        r = await self._http.fetch_absolute(ch.image_url)
        if r.status_code != 200:
            raise RuTrackerError(f"Captcha image not available (HTTP {r.status_code})")
        return r.content, r.headers.get("content-type", "image/jpeg")

    # --- login -----------------------------------------------------------------
    async def login(
        self, captcha_id: str | None = None, captcha_code: str | None = None
    ) -> LoginResult:
        username, password = self._credentials()
        if not username or not password:
            raise NotConfiguredError("RuTracker username and password are not set")
        # ASCII button value (as Jackett): FlareSolverr submits forms as UTF-8.
        form = {"login_username": username, "login_password": password, "login": "Login"}
        if captcha_id:
            ch = self.captcha(captcha_id)
            if ch is None:
                raise LoginFailedError("Captcha expired — start the login again")
            form["cap_sid"] = ch.sid
            form[ch.code_field] = (captcha_code or "").strip()
            self._captchas.pop(captcha_id, None)
        else:
            page = await self._http.request("GET", LOGIN)
            kind = parse.classify(page.text)
            if kind is PageKind.LOGGED_IN:
                return self._logged_in(parse.logged_in_user(page.text) or username)
            if kind is PageKind.CAPTCHA:
                return LoginResult("captcha", captcha_id=self._remember(parse.captcha(page.text)))  # type: ignore[arg-type]
            if kind is not PageKind.LOGIN_FORM:
                raise UnexpectedPageError(
                    f"Unexpected login page: {parse.page_summary(page.text, page.status_code)}"
                )
        resp = await self._http.request("POST", LOGIN, form=form)
        kind = parse.classify(resp.text)
        if kind is PageKind.LOGGED_IN:
            return self._logged_in(parse.logged_in_user(resp.text) or username)
        if kind is PageKind.CAPTCHA:
            return LoginResult("captcha", captcha_id=self._remember(parse.captcha(resp.text)))  # type: ignore[arg-type]
        if kind is PageKind.LOGIN_FORM:
            message = parse.login_error(resp.text) or "RuTracker rejected the login"
            self._store.record_error(f"Login failed: {message}")
            raise LoginFailedError(message)
        raise UnexpectedPageError(
            f"Unexpected page after login: {parse.page_summary(resp.text, resp.status_code)}"
        )

    def _logged_in(self, user: str) -> LoginResult:
        now = datetime.now(UTC)
        self._store.mark_ok(username=user, logged_in_at=now)
        return LoginResult("ok", username=user)

    async def check(self) -> str | None:
        """Logged-in username if the stored session is valid (one cheap request)."""
        page = await self._http.request("GET", "forum/index.php")
        kind = parse.classify(page.text)
        if kind is PageKind.LOGGED_IN:
            user = parse.logged_in_user(page.text)
            self._store.mark_ok(username=user)
            return user
        if kind is PageKind.LOGIN_FORM:
            return None
        raise UnexpectedPageError(
            f"Unexpected page: {parse.page_summary(page.text, page.status_code)}"
        )

    def logout(self) -> None:
        self._store.clear()

    # --- search / download -----------------------------------------------------
    async def search(self, query: str, forums: list[int] | None = None) -> list[parse.SearchRow]:
        params = {"nm": search_term(query)}
        if forums:
            params["f"] = ",".join(str(f) for f in forums)
        page = await self._http.request("GET", SEARCH, params=params)
        kind = parse.classify(page.text)
        if kind is PageKind.LOGIN_FORM:
            # Positively logged out: log in once (never in a loop) and retry.
            result = await self.login()
            if result.status != "ok":
                raise CaptchaRequiredError(
                    "RuTracker asks for a captcha — log in on the settings page"
                )
            page = await self._http.request("GET", SEARCH, params=params)
            kind = parse.classify(page.text)
        if kind is PageKind.CAPTCHA:
            raise CaptchaRequiredError("RuTracker asks for a captcha — log in on the settings page")
        if kind is not PageKind.LOGGED_IN:
            raise UnexpectedPageError(
                f"Unexpected search page: {parse.page_summary(page.text, page.status_code)}",
                status=page.status_code,
            )
        self._store.mark_ok()
        self.last_forums = parse.forums(page.text) or self.last_forums
        return parse.search_rows(page.text)

    async def topic(self, topic_id: int) -> parse.TopicInfo:
        """Title and section of a topic, from its page."""
        params = {"t": str(topic_id)}
        page = await self._http.request("GET", TOPIC, params=params)
        kind = parse.classify(page.text)
        if kind is PageKind.LOGIN_FORM:
            result = await self.login()
            if result.status != "ok":
                raise CaptchaRequiredError(
                    "RuTracker asks for a captcha — log in on the settings page"
                )
            page = await self._http.request("GET", TOPIC, params=params)
            kind = parse.classify(page.text)
        if kind is PageKind.CAPTCHA:
            raise CaptchaRequiredError("RuTracker asks for a captcha — log in on the settings page")
        info = parse.topic_info(page.text) if kind is PageKind.LOGGED_IN else None
        if info is None:
            raise UnexpectedPageError(
                f"Unexpected topic page: {parse.page_summary(page.text, page.status_code)}"
            )
        self._store.mark_ok()
        return info

    async def download(self, topic_id: int) -> bytes:
        resp = await self._http.request("GET", DOWNLOAD, params={"t": str(topic_id)})
        if "bittorrent" not in resp.headers.get("content-type", "") and not resp.content.startswith(
            b"d8:"
        ):
            raise RuTrackerError("RuTracker did not return a .torrent file (not logged in?)")
        self._store.mark_ok()
        return resp.content

    def topic_url(self, topic_id: int) -> str:
        return self._http.url(f"forum/viewtopic.php?t={topic_id}")
