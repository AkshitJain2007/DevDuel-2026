"""Run after seed_demo with Django listening on 127.0.0.1:8000."""

import json
import os
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, ProxyHandler, Request, build_opener

import environ

BASE = "http://127.0.0.1:8000/api/v1/"


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Browser:
    def __init__(self):
        self.http = build_opener(ProxyHandler({}), NoRedirects(), HTTPCookieProcessor(CookieJar()))
        self.token = None

    def api(self, path, body=None, expected=200, *, key=None):
        request = Request(BASE + path, headers={"Accept": "application/json"})
        if body is not None:
            request.data = json.dumps(body).encode()
            request.add_header("Content-Type", "application/json")
            if key is not None:
                request.add_header("Idempotency-Key", str(key))
            if self.token:
                request.add_header("X-CSRFToken", self.token)
        try:
            response = self.http.open(request, timeout=10)
        except HTTPError as error:
            response = error
        with response:
            if response.status != expected:
                raise RuntimeError(f"{path} returned HTTP {response.status}, expected {expected}")
            assert response.headers["Cache-Control"] == "no-store"
            result = json.load(response)
        assert result["serverTime"].endswith("Z")
        if expected >= 400:
            return result["error"]["code"]
        data = result["data"]
        if path.startswith("auth/"):
            self.token = data["csrfToken"]
        return data

    def login(self, name):
        password = os.environ[f"DEMO_{name.upper()}_PASSWORD"]
        return self.api("auth/login", {"username": name, "password": password})["user"]


def main():
    environ.Env.read_env(Path(__file__).resolve().parents[1] / ".env")
    first, second = Browser(), Browser()
    assert first.api("health") == {"ok": True}
    assert first.api("locations", expected=401) == "LOGIN_REQUIRED"
    assert first.api("auth/login", {}, 403) == "CSRF"
    print("Health 200, anonymous locations 401, missing CSRF 403")
    for browser in (first, second):
        assert browser.api("auth/session")["user"] is None
    a = first.login("requester_1")
    b = second.login("runner_1")
    assert a["id"] != b["id"]
    for browser, user in ((first, a), (second, b)):
        assert browser.api("auth/session")["user"] == user
        locations = browser.api("locations")
        assert any(loc["name"] == "Main Gate" for loc in locations)
    print(f"Two isolated logins, sessions and locations 200 ({len(locations)} locations)")
    assert first.api("auth/logout", {})["user"] is None
    assert first.api("locations", expected=401) == "LOGIN_REQUIRED"
    assert second.api("auth/session")["user"] == b
    assert first.login("requester_1") == a
    for browser in (first, second):
        assert browser.api("auth/logout", {})["user"] is None
        assert browser.api("locations", expected=401) == "LOGIN_REQUIRED"
    print("Logout isolated, re-login 200, both sessions revoked, protected requests 401")


if __name__ == "__main__":
    main()
