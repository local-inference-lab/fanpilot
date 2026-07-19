"""ASRock Rack BMC (AMI MegaRAC) REST client for fan control.

This talks to the BMC web API, *not* IPMI raw commands. On the boards this was
built for (ASRock Rack GENOAD24QM32 family), the classic ``ipmitool raw 0x3a``
fan OEM commands are not implemented, and probing undocumented raw commands has
hung both the BMC and the host. The web API used by the BMC's own UI is the
supported, stable path:

    POST   /api/session                    login  -> CSRFToken + session cookie
    DELETE /api/session                    logout
    GET    /api/settings/fan/mode          per-fan mode (0=auto,1=custom,2=manual)
    POST   /api/settings/fan/mode
    GET    /api/settings/fan/manual        per-fan manual duty (0-100 %)
    POST   /api/settings/fan/manual
    GET    /api/dashboardsensors           sensor list
    GET    /api/detail_sensors_readings    sensor readings (fan RPM, temps, volts)
"""
from __future__ import annotations

import json
import logging
import ssl
import urllib.error
import urllib.parse
import urllib.request

from .config import BMCConfig

log = logging.getLogger("fanpilot.bmc")

MODE_AUTO = 0
MODE_CUSTOM = 1
MODE_MANUAL = 2


class BMCClient:
    """Thin, session-caching client. Re-logs in automatically on 401/403."""

    def __init__(self, cfg: BMCConfig):
        self.cfg = cfg
        self._ctx = ssl.create_default_context()
        if not cfg.verify_tls:
            self._ctx.check_hostname = False
            self._ctx.verify_mode = ssl.CERT_NONE
        self._cookie: str | None = None
        self._csrf: str | None = None

    # -- low level --------------------------------------------------------

    def _login(self) -> None:
        data = urllib.parse.urlencode(
            {"username": self.cfg.user, "password": self.cfg.password}).encode()
        req = urllib.request.Request(
            f"{self.cfg.url}/api/session", data=data, method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=self.cfg.timeout_s, context=self._ctx) as r:
            body = json.loads(r.read())
            if "CSRFToken" not in body:
                raise RuntimeError(f"BMC login response has no CSRFToken: {body}")
            cookies = [v.split(";", 1)[0]
                       for k, v in r.headers.items() if k.lower() == "set-cookie"]
            self._cookie = "; ".join(cookies)
            self._csrf = body["CSRFToken"]

    def _headers(self, json_body: bool = False) -> dict[str, str]:
        h = {"Cookie": self._cookie or "", "X-CSRFTOKEN": self._csrf or ""}
        if json_body:
            h["Content-Type"] = "application/json"
        return h

    def _request(self, method: str, path: str, payload=None, _retry: bool = True):
        if self._cookie is None:
            self._login()
        body = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            f"{self.cfg.url}{path}", data=body, method=method,
            headers=self._headers(json_body=payload is not None))
        try:
            with urllib.request.urlopen(req, timeout=self.cfg.timeout_s, context=self._ctx) as r:
                raw = r.read()
                if not raw:
                    return None
                try:
                    return json.loads(raw)
                except ValueError:
                    return raw
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and _retry:
                self._cookie = self._csrf = None
                return self._request(method, path, payload, _retry=False)
            raise

    def get(self, path: str):
        return self._request("GET", path)

    def post(self, path: str, payload):
        return self._request("POST", path, payload)

    def logout(self) -> None:
        try:
            if self._cookie is not None:
                self._request("DELETE", "/api/session")
        except Exception as e:  # best effort
            log.debug("logout failed: %s", e)

    # -- fan helpers ------------------------------------------------------

    def get_fan_mode(self) -> dict:
        return self.get("/api/settings/fan/mode")

    def get_fan_manual(self) -> dict:
        return self.get("/api/settings/fan/manual")

    def set_fan_mode(self, mode_doc: dict) -> None:
        self.post("/api/settings/fan/mode", mode_doc)

    def set_fan_manual(self, manual_doc: dict) -> None:
        self.post("/api/settings/fan/manual", manual_doc)

    def ensure_manual_mode(self, fans: list[int]) -> dict:
        """Put the given fan IDs into manual mode. Returns the *previous* mode
        document so the caller can restore it later."""
        cur = self.get_fan_mode()
        new = dict(cur)
        changed = False
        for i in fans:
            key = f"fan{i}"
            if cur.get(key) != MODE_MANUAL:
                new[key] = MODE_MANUAL
                changed = True
                log.info("FAN%d: mode %s -> manual", i, cur.get(key))
        if changed:
            self.set_fan_mode(new)
        return cur

    def apply_duty(self, fans: list[int], pwm: int) -> None:
        pwm = max(0, min(100, int(pwm)))
        cur = self.get_fan_manual()
        new = dict(cur)
        for i in fans:
            new[f"duty{i}"] = pwm
        self.set_fan_manual(new)

    def restore(self, mode_doc: dict, manual_doc: dict | None = None) -> None:
        try:
            self.set_fan_mode(mode_doc)
            log.info("Restored BMC fan modes.")
        except Exception as e:
            log.error("restore fan modes failed: %s", e)
        if manual_doc is not None:
            try:
                self.set_fan_manual(manual_doc)
                log.info("Restored BMC fan duty.")
            except Exception as e:
                log.error("restore fan duty failed: %s", e)
