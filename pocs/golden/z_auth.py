"""Session 3, item 7: what the stack (Fiat off, no authentication) reports for the current user.

Writes fixtures/spinnaker/1.25.4/features/auth/. Run: uv run python pocs/golden/z_auth.py
"""

from __future__ import annotations

from cases import wait
from features import F, Case, ensure_app, pipeline, save
from lib import session

APP = "refapp"


def main() -> None:
    with session(f"{F}/auth/anonymous") as cap:
        ensure_app(cap, APP)
        cap.call("auth-user", "GET", "/auth/user", note="no credentials")
        cap.call("auth-user-with-header", "GET", "/auth/user",
                 headers={"X-SPINNAKER-USER": "someone@example.invalid"},
                 note="X-SPINNAKER-USER header, no credentials")
        cap.call("credentials", "GET", "/credentials", note="accounts as anonymous")
        cap.call("applications", "GET", "/applications", note="applications as anonymous")
        body = pipeline(APP, "auth-anon", [wait("1", "Short", 1)])
        cap.save("pipeline.json", body)
        save(cap, body)
        c = Case(cap, APP)
        c.trigger("a", body["name"], {"type": "manual"})
        c.wait_status("a", {"SUCCEEDED", "TERMINAL", "CANCELED"}, 300)
        c.done()


if __name__ == "__main__":
    main()
