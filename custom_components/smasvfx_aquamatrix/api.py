"""AQUAmatrix SMASVFX API Client with MFA Support."""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import urljoin

from aiohttp import ClientResponse, ClientSession


class SMASVFXClient:
    """Client for AQUAmatrix SMASVFX web portal."""

    def __init__(
        self,
        session: ClientSession,
        base_url: str,
        tenant: str,
        username: str,
        password: str,
        logger: logging.Logger,
    ) -> None:
        """Initialize the API client."""
        self._session = session
        self._base = base_url.rstrip("/")
        self._tenant = tenant.strip("/")
        self._username = username
        self._password = password
        self._logger = logger
        self._rvt: str | None = None
        self._mfa_url: str | None = None
        self._mfa_html: str | None = None
        self._mfa_verified: bool = False

    def _url(self, path: str) -> str:
        """Construct a full URL for the given path."""
        return f"{self._base}/{self._tenant}/{path.lstrip('/')}"

    async def _fetch(self, method: str, url: str, **kwargs: Any) -> tuple[ClientResponse, str]:
        """Perform an HTTP request and return the response and body."""
        self._logger.debug("SMASVFX %s %s", method, url)
        async with self._session.request(method, url, **kwargs) as resp:
            text = await resp.text()
            self._logger.debug("SMASVFX %s %s -> %s head=%s", method, url, resp.status, text[:250])
            return resp, text

    async def _get_login_page(self) -> tuple[str, str]:
        """Retrieve the login page and its URL."""
        login_url = self._url("Account/Login")
        headers = {"User-Agent": "HomeAssistant", "Accept-Language": "pt-PT,pt;q=0.9,en;q=0.8"}
        resp, text = await self._fetch("GET", login_url, headers=headers)
        if resp.status >= 400:
            raise Exception(f"Login GET failed: {resp.status}")
        return login_url, text

    def _extract_form_html(
        self, html: str, form_id: str | None = None, action_substr: str | None = None
    ) -> str | None:
        """Extract a specific <form> block by id or action substring, or the first form."""
        for m in re.finditer(r"<form\b[^>]*>(.*?)</form>", html, re.I | re.S):
            form_tag_and_body = m.group(0)
            if form_id and re.search(rf'\bid=["\']?{re.escape(form_id)}["\']?', form_tag_and_body, re.I):
                return form_tag_and_body
            if action_substr and action_substr.lower() in form_tag_and_body.lower():
                return form_tag_and_body
        if not form_id and not action_substr:
            m = re.search(r"<form\b[^>]*>(.*?)</form>", html, re.I | re.S)
            return m.group(0) if m else None
        return None

    def _parse_form_block(
        self, page_url: str, form_html: str
    ) -> tuple[str, dict[str, str], list[tuple[str, str]]]:
        """Parse a <form> HTML snippet into (action_url, hidden/checked fields, text_inputs)."""
        action_m = re.search(r'action=["\']([^"\']*)["\']', form_html, re.I)
        action = action_m.group(1) if action_m else ""
        action_url = urljoin(page_url, action) if action else page_url

        inputs = re.findall(r"<input[^>]*>", form_html, re.I)
        data: dict[str, str] = {}
        text_inputs: list[tuple[str, str]] = []
        radio_groups: dict[str, list[tuple[str, bool]]] = {}

        for inp in inputs:
            name_m = re.search(r'name=["\']([^"\']+)["\']', inp, re.I)
            if not name_m:
                continue
            name = name_m.group(1)
            type_m = re.search(r'type=["\']([^"\']+)["\']', inp, re.I)
            itype = type_m.group(1).lower() if type_m else "text"
            val_m = re.search(r'value=["\']([^"\']*)["\']', inp, re.I)
            value = val_m.group(1) if val_m else ""

            if "__RequestVerificationToken" in name or itype == "hidden":
                data[name] = value
            elif itype == "radio":
                is_checked = bool(re.search(r"\bchecked\b", inp, re.I))
                radio_groups.setdefault(name, []).append((value, is_checked))
            elif itype in ("submit", "button", "image", "reset"):
                continue
            else:
                text_inputs.append((name, itype))

        for rname, options in radio_groups.items():
            chosen = next((val for val, chk in options if chk), options[0][0])
            data[rname] = chosen

        return action_url, data, text_inputs

    def _parse_post_form(
        self,
        page_url: str,
        html: str,
        form_id: str | None = None,
        action_substr: str | None = None,
    ) -> tuple[str, dict[str, str], list[tuple[str, str]]]:
        """Parse a form on a page into (action_url, hidden/checked fields, text_inputs)."""
        form_html = self._extract_form_html(html, form_id=form_id, action_substr=action_substr)
        if not form_html:
            self._logger.debug(
                "SMASVFX form (id=%s, action=%s) not found at %s; html_head=%s",
                form_id,
                action_substr,
                page_url,
                html[:800],
            )
            raise Exception(f"POST form not found at {page_url}")
        return self._parse_form_block(page_url, form_html)

    def _parse_login_form(self, base_url: str, html: str) -> tuple[str, dict[str, str], str, str]:
        """Parse the login form to extract the action URL and fields."""
        action_url, data, text_inputs = self._parse_post_form(base_url, html)
        username_candidates: list[str] = []
        password_name: str | None = None

        for name, itype in text_inputs:
            if itype == "password":
                password_name = name
            else:
                username_candidates.append(name)

        user_field = (
            "UserCode"
            if "UserCode" in username_candidates
            else (username_candidates[0] if username_candidates else "Email")
        )
        if password_name is None:
            password_name = "Password"

        data[user_field] = self._username
        data[password_name] = self._password
        if "RememberMe" in data or "RememberMe" in html:
            data["RememberMe"] = "true"

        self._logger.debug(
            "SMASVFX login form: action=%s user_field=%s pass_field=%s",
            action_url,
            user_field,
            password_name,
        )
        return action_url, data, user_field, password_name

    async def _trigger_mfa_send(self, page_url: str, html: str) -> None:
        """Submit #tfaForm (SubmitContact) to dispatch the MFA code while keeping TwoFactorAuth HTML for OTP."""
        try:
            action_url, data, _ = self._parse_post_form(
                page_url, html, form_id="tfaForm", action_substr="SubmitContact"
            )
        except Exception as err:
            self._logger.debug("SMASVFX #tfaForm not found on %s: %s", page_url, err)
            return

        if "ContactType" not in data:
            data["ContactType"] = "E"

        self._logger.debug(
            "SMASVFX submitting MFA delivery selection ('Enviar') to %s with keys=%s",
            action_url,
            list(data.keys()),
        )
        headers = {
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": self._base,
            "Referer": page_url,
            "User-Agent": "HomeAssistant",
        }
        resp, body = await self._fetch(
            "POST", action_url, data=data, headers=headers, allow_redirects=True
        )
        self._logger.debug(
            "SMASVFX SubmitContact response status=%s body=%s", resp.status, body[:300]
        )

    async def login(self) -> str:
        """Perform login and trigger email MFA code."""
        self._mfa_url = None
        self._mfa_html = None
        self._mfa_verified = False

        login_url, html = await self._get_login_page()
        action_url, data, _, _ = self._parse_login_form(login_url, html)
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": self._base,
            "Referer": login_url,
            "User-Agent": "HomeAssistant",
        }
        resp, text = await self._fetch(
            "POST", action_url, data=data, headers=headers, allow_redirects=True
        )
        if resp.status >= 400:
            raise Exception(f"Login POST failed: {resp.status}")

        final_url = str(resp.url)
        self._logger.debug("SMASVFX login final_url: %s", final_url)

        is_mfa = (
            "TwoFactorAuth" in final_url
            or "VerifyCode" in final_url
            or "otpForm" in text
            or "SubmitOTP" in text
            or "Validação" in text
            or "código de segurança" in text.lower()
        )
        if is_mfa:
            self._mfa_url = final_url
            self._mfa_html = text
            await self._trigger_mfa_send(final_url, text)
            self._logger.info("SMASVFX MFA verification code triggered (page=%s).", final_url)
            return "mfa_required"

        try:
            await self._refresh_page_token()
            return "success"
        except Exception:
            return "mfa_required"

    async def verify_mfa(self, code: str) -> bool:
        """Submit the email verification MFA code via #otpForm (SubmitOTP)."""
        if self._mfa_verified:
            return True

        page_url = self._mfa_url or self._url("Account/TwoFactorAuth")
        html = self._mfa_html

        if not html or "otpForm" not in html:
            headers = {"User-Agent": "HomeAssistant", "Accept-Language": "pt-PT,pt;q=0.9,en;q=0.8"}
            resp, fetched_html = await self._fetch("GET", page_url, headers=headers)
            if resp.status < 400 and "otpForm" in fetched_html:
                html = fetched_html
                self._mfa_html = fetched_html

        if not html:
            return False

        action_url, payload, _ = self._parse_post_form(
            page_url, html, form_id="otpForm", action_substr="SubmitOTP"
        )
        payload["OTPCode"] = code.strip()

        self._logger.debug(
            "SMASVFX verify_mfa posting to %s (keys=%s)",
            action_url,
            list(payload.keys()),
        )
        post_headers = {
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": self._base,
            "Referer": page_url,
            "User-Agent": "HomeAssistant",
        }
        resp, text = await self._fetch(
            "POST", action_url, data=payload, headers=post_headers, allow_redirects=True
        )
        self._logger.debug(
            "SMASVFX verify_mfa post status=%s final_url=%s body=%s",
            resp.status,
            resp.url,
            text[:300],
        )

        if resp.status >= 400:
            return False

        stripped = text.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                succeeded = (
                    parsed.get("Succeeded") if "Succeeded" in parsed else parsed.get("succeeded")
                )
                if not succeeded:
                    return False

                self._mfa_verified = True
                redirect_url = parsed.get("RedirectUrl") or parsed.get("redirectUrl")
                if redirect_url:
                    target_url = urljoin(str(resp.url), str(redirect_url))
                    await self._fetch("GET", target_url, headers={"User-Agent": "HomeAssistant"})
                try:
                    await self._refresh_page_token()
                except Exception as err:
                    self._logger.debug("SMASVFX post-MFA token refresh deferred: %s", err)
                return True
            except Exception as err:
                self._logger.debug("SMASVFX could not parse OTP JSON response: %s", err)
                return False

        lower_text = text.lower()
        if any(err_word in lower_text for err_word in ("inválid", "incorreto", "expirad")):
            return False

        try:
            await self._refresh_page_token()
            self._mfa_verified = True
            return True
        except Exception:
            return False

    def _extract_cookie_token(self) -> str | None:
        """Extract the request verification token from cookies."""
        jar = self._session.cookie_jar
        for cookie in jar:
            if cookie.key.startswith("__RequestVerificationToken"):
                return cookie.value
        return None

    async def _refresh_page_token(self) -> str:
        """Refresh the page verification token."""
        url = self._url("ReadingsAndConsumptions")
        resp, text = await self._fetch("GET", url, headers={"User-Agent": "HomeAssistant"})
        if "Account/Login" in str(resp.url) or "TwoFactorAuth" in str(resp.url):
            self._rvt = None
            raise Exception("Session not authenticated")
        m = re.search(r'name="__RequestVerificationToken"[^>]*value="([^"]+)"', text, re.I)
        if m:
            self._rvt = m.group(1)
        return self._rvt or ""

    def _ajax_headers(self, referer_path: str, pair_tokens: bool = False) -> dict[str, str]:
        """Prepare AJAX headers for API requests."""
        ref = self._url(referer_path)
        rvt = self._rvt or ""
        headers = {
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/plain, */*",
            "Referer": ref,
            "User-Agent": "HomeAssistant",
        }
        if rvt:
            if pair_tokens:
                cookie_tok = self._extract_cookie_token() or ""
                value = f"{rvt}:{cookie_tok}" if cookie_tok else rvt
                headers["RequestVerificationToken"] = value
                headers["X-RequestVerificationToken"] = value
            else:
                headers["RequestVerificationToken"] = rvt
                headers["X-RequestVerificationToken"] = rvt
        return headers

    async def _get_json_once(self, path: str, referer_path: str, pair_tokens: bool) -> Any:
        """Perform a single JSON fetch attempt."""
        url = self._url(path)
        headers = self._ajax_headers(referer_path, pair_tokens=pair_tokens)
        self._logger.debug("SMASVFX GET %s (pair=%s)", url, pair_tokens)
        async with self._session.get(url, headers=headers) as resp:
            text = await resp.text()
            self._logger.debug("SMASVFX GET %s status=%s head=%s", path, resp.status, text[:200])
            if resp.status != 200:
                raise Exception(f"GET {path} failed: {resp.status}; head={text[:200]}")
            try:
                return await resp.json(content_type=None)
            except Exception:
                return json.loads(text)

    async def _get_json(self, path: str, referer_path: str) -> Any:
        """Get JSON with token refresh and login retry if needed."""
        try:
            return await self._get_json_once(path, referer_path, pair_tokens=False)
        except Exception as e1:
            self._logger.debug("SMASVFX first GET failed: %s", e1)
            await self._refresh_page_token()
            try:
                return await self._get_json_once(path, referer_path, pair_tokens=True)
            except Exception:
                login_result = await self.login()
                if login_result == "mfa_required":
                    raise Exception(
                        "MFA challenge triggered during runtime. Re-authentication requires a verification code."
                    ) from e1
                return await self._get_json_once(path, referer_path, pair_tokens=True)

    async def _try_paths(self, paths: list[str], referer_path: str) -> Any:
        """Try multiple paths sequentially until one succeeds."""
        last_exc: Exception | None = None
        for p in paths:
            try:
                return await self._get_json(p, referer_path)
            except Exception as e:
                last_exc = e
                self._logger.debug("SMASVFX path failed %s -> %s", p, e)

        if last_exc and "MFA" in str(last_exc):
            raise Exception("MFA challenge triggered during runtime.") from last_exc

        raise last_exc or Exception("All paths failed")

    async def get_last_reading(self) -> Any:
        """Retrieve the last meter reading."""
        return await self._try_paths(
            ["ReadingsAndConsumptions/GetLastReadingInfo"],
            "ReadingsAndConsumptions",
        )

    async def get_consumptions_graph(self) -> Any:
        """Retrieve the consumption graph data."""
        return await self._try_paths(
            ["ReadingsAndConsumptions/GetConsumptionsGraph"],
            "ReadingsAndConsumptions",
        )

    async def get_billed_graph(self) -> Any:
        """Retrieve the billing graph data."""
        return await self._get_json("Billing/GetBilledValuesGraph", "Home/Index")

    async def get_billing_info(self) -> Any:
        """Retrieve billing and debt information."""
        return await self._get_json("Billing/GetBillingInfo", "Home/Index")


