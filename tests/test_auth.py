"""Registration, sign-in, token refresh and sign-out."""

import pytest
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken

pytestmark = pytest.mark.django_db


def test_register_then_use_the_returned_token(api):
    registered = api.post(
        "/api/auth/register/",
        {"email": "ruth@example.com", "password": "testpass123", "displayName": "Ruth"},
        format="json",
    ).json()

    api.credentials(HTTP_AUTHORIZATION=f"Bearer {registered['tokens']['access']}")
    me = api.get("/api/auth/me/")
    assert me.status_code == 200
    assert me.json()["email"] == "ruth@example.com"


def test_email_is_normalised_and_unique(api):
    first = api.post(
        "/api/auth/register/",
        {"email": "Ruth@Example.com", "password": "testpass123", "displayName": "Ruth"},
        format="json",
    )
    assert first.status_code == 201
    assert first.json()["user"]["email"] == "ruth@example.com"

    second = api.post(
        "/api/auth/register/",
        {"email": "ruth@example.com", "password": "testpass123", "displayName": "Ruth"},
        format="json",
    )
    assert second.status_code == 400
    assert "email" in second.json()


def test_a_short_password_is_rejected_the_way_the_client_expects(api):
    """The client's zod schema says 6+; the server must agree, not surprise it."""
    response = api.post(
        "/api/auth/register/",
        {"email": "ruth@example.com", "password": "short", "displayName": "Ruth"},
        format="json",
    )
    assert response.status_code == 400
    assert "password" in response.json()


def test_bad_credentials_do_not_reveal_whether_the_account_exists(api, host):
    unknown = api.post(
        "/api/auth/login/",
        {"email": "nobody@example.com", "password": "testpass123"},
        format="json",
    )
    wrong_password = api.post(
        "/api/auth/login/",
        {"email": host.email, "password": "wrongwrong"},
        format="json",
    )
    assert unknown.status_code == wrong_password.status_code == 400
    assert unknown.json()["detail"] == wrong_password.json()["detail"]


def test_me_requires_a_token(api):
    assert api.get("/api/auth/me/").status_code == 401


def test_an_expired_or_bogus_token_is_a_401(api):
    """401 is what drives the client's refresh-then-retry interceptor."""
    api.credentials(HTTP_AUTHORIZATION="Bearer not-a-real-token")
    assert api.get("/api/auth/me/").status_code == 401


def test_refresh_issues_a_working_access_token(api, host):
    tokens = api.post(
        "/api/auth/login/",
        {"email": host.email, "password": "testpass123"},
        format="json",
    ).json()["tokens"]

    refreshed = api.post("/api/auth/refresh/", {"refresh": tokens["refresh"]}, format="json")
    assert refreshed.status_code == 200

    api.credentials(HTTP_AUTHORIZATION=f"Bearer {refreshed.json()['access']}")
    assert api.get("/api/auth/me/").status_code == 200


def test_logout_revokes_the_refresh_token(api, host):
    """Signing out must actually end the session, not just forget it locally."""
    tokens = api.post(
        "/api/auth/login/",
        {"email": host.email, "password": "testpass123"},
        format="json",
    ).json()["tokens"]

    api.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
    assert api.post("/api/auth/logout/").status_code == 204
    assert BlacklistedToken.objects.filter(token__user=host).exists()

    api.credentials()
    replayed = api.post("/api/auth/refresh/", {"refresh": tokens["refresh"]}, format="json")
    assert replayed.status_code == 401


def test_profile_updates_are_limited_to_safe_fields(auth, host):
    client = auth(host)
    response = client.patch(
        "/api/auth/me/",
        {"displayName": "Mike", "xp": 999_999, "role": "host"},
        format="json",
    )
    assert response.status_code == 200
    assert response.json()["displayName"] == "Mike"

    host.refresh_from_db()
    assert host.xp == 0  # `xp` is earned, never asserted by the client


def test_level_is_derived_from_xp_not_set_by_the_client(auth, host):
    host.xp = 1_600
    host.save(update_fields=["xp"])
    assert auth(host).get("/api/auth/me/").json()["level"] == "kingdom_worker"


# --------------------------------------------------------------------------- #
# Password reset
# --------------------------------------------------------------------------- #


def _reset_link_parts(message) -> tuple[str, str]:
    from urllib.parse import parse_qs, urlparse

    link = next(word for word in message.body.split() if word.startswith("biblegolf://"))
    query = parse_qs(urlparse(link).query)
    return query["uid"][0], query["token"][0]


def test_a_reset_link_sets_a_new_password(api, host, mailoutbox):
    response = api.post("/api/auth/password-reset/", {"email": host.email}, format="json")
    assert response.status_code == 204

    reset_mail = [m for m in mailoutbox if "Reset" in m.subject]
    assert len(reset_mail) == 1
    uid, token = _reset_link_parts(reset_mail[0])

    confirmed = api.post(
        "/api/auth/password-reset/confirm/",
        {"uid": uid, "token": token, "password": "a-brand-new-secret"},
        format="json",
    )
    assert confirmed.status_code == 204
    login = api.post(
        "/api/auth/login/",
        {"email": host.email, "password": "a-brand-new-secret"},
        format="json",
    )
    assert login.status_code == 200


def test_a_reset_request_ignores_email_case(api, host, mailoutbox):
    api.post("/api/auth/password-reset/", {"email": host.email.upper()}, format="json")
    assert [m for m in mailoutbox if "Reset" in m.subject]


def test_a_failing_mail_server_does_not_reveal_the_account(api, host, monkeypatch):
    """A 500 for a real address and a 204 for an unknown one would enumerate accounts."""

    def broken(*args, **kwargs):
        raise OSError("SMTP down")

    monkeypatch.setattr("apps.accounts.serializers.send_password_reset_email", broken)
    response = api.post("/api/auth/password-reset/", {"email": host.email}, format="json")
    assert response.status_code == 204


def test_a_reset_enforces_the_same_password_rules_as_register(api, host, mailoutbox):
    api.post("/api/auth/password-reset/", {"email": host.email}, format="json")
    uid, token = _reset_link_parts([m for m in mailoutbox if "Reset" in m.subject][0])

    response = api.post(
        "/api/auth/password-reset/confirm/",
        {"uid": uid, "token": token, "password": "123456"},
        format="json",
    )
    assert response.status_code == 400
    assert "password" in response.json()


def test_registration_sends_a_welcome_email_once_committed(
    api, mailoutbox, monkeypatch, django_capture_on_commit_callbacks
):
    class InlineThread:
        def __init__(self, target, args, daemon):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr("apps.accounts.signals.threading.Thread", InlineThread)
    with django_capture_on_commit_callbacks(execute=True):
        response = api.post(
            "/api/auth/register/",
            {
                "email": "new@example.com",
                "displayName": "Newcomer",
                "password": "a-fine-password",
            },
            format="json",
        )
    assert response.status_code == 201
    assert [m.to for m in mailoutbox if "Welcome" in m.subject] == [["new@example.com"]]
