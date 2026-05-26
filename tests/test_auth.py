import pytest

from bt_api_aliceblue.auth import (
    LIVE_BASE_URL,
    PAPER_BASE_URL,
    build_auth_headers,
    resolve_base_url,
    validate_credentials,
)


def test_resolve_base_url_for_paper_and_live() -> None:
    assert resolve_base_url(True) == PAPER_BASE_URL
    assert resolve_base_url(False) == LIVE_BASE_URL


def test_build_auth_headers_uses_aliceblue_header_shape() -> None:
    headers = build_auth_headers(session_id="demo-session", username="demo-user")

    assert headers["Authorization"] == "Bearer demo-user demo-session"
    assert headers["Accept"] == "application/json"


@pytest.mark.parametrize(
    ("session_id", "username"),
    [("", "demo-user"), ("demo-session", "")],
)
def test_validate_credentials_rejects_missing_values(session_id: str, username: str) -> None:
    with pytest.raises(ValueError):
        validate_credentials(session_id=session_id, username=username)
