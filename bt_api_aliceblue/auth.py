from __future__ import annotations

PAPER_BASE_URL = "https://ant.aliceblueonline.com/rest/AliceBlueAPIService"
LIVE_BASE_URL = "https://ant.aliceblueonline.com/rest/AliceBlueAPIService"


def resolve_base_url(paper: bool) -> str:
    return PAPER_BASE_URL if paper else LIVE_BASE_URL


def validate_credentials(*, session_id: str, username: str) -> None:
    if not session_id:
        raise ValueError("aliceblue session_id must not be empty")
    if not username:
        raise ValueError("aliceblue username must not be empty")


def build_auth_headers(*, session_id: str, username: str) -> dict[str, str]:
    validate_credentials(session_id=session_id, username=username)
    return {
        "Authorization": f"Bearer {username} {session_id}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
