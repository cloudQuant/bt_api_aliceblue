"""Tests for Aliceblue environment separation (`live`/`sandbox`/`paper`) and SSO/JWT auth."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime

import pytest
from bt_api_base.contracts.errors import ContractError

from bt_api_aliceblue.auth import (
    build_aliceblue_headers,
    build_noren_ws_connect_payload,
    build_order_ws_subscribe_payload,
    build_sso_login_url,
    compute_aliceblue_checksum,
    compute_noren_ws_susertoken,
    extract_aliceblue_credentials,
    extract_sso_callback_params,
    is_session_expired,
    resolve_base_url,
)
from bt_api_aliceblue.environment import (
    LIVE_MARKET_WS_URL,
    LIVE_ORDER_WS_URL,
    LIVE_REST_BASE_URL,
    PAPER_LOCAL_REST_BASE_URL,
    parse_aliceblue_environment,
    resolve_endpoint_profile,
    validate_environment_url,
)
from tests.conftest import (
    DEMO_API_SECRET,
    DEMO_APP_CODE,
    DEMO_AUTH_CODE,
    DEMO_USER_ID,
    DEMO_USER_SESSION,
    SANDBOX_TEST_BASE_URL,
)


def _make_jwt(exp_epoch: int) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"RS256","typ":"JWT"}').decode().rstrip("=")
    payload = (
        base64.urlsafe_b64encode(json.dumps({"exp": exp_epoch, "sub": "u1"}).encode())
        .decode()
        .rstrip("=")
    )
    return f"{header}.{payload}.sig"


def test_live_vs_paper_vs_sandbox_url_separation() -> None:
    live_prof = resolve_endpoint_profile("live")
    paper_prof = resolve_endpoint_profile("paper")
    sandbox_prof = resolve_endpoint_profile("sandbox", custom_rest_url=SANDBOX_TEST_BASE_URL)

    assert live_prof.rest_base_url == LIVE_REST_BASE_URL == "https://a3.aliceblueonline.com"
    assert live_prof.market_ws_url == LIVE_MARKET_WS_URL
    assert live_prof.order_ws_url == LIVE_ORDER_WS_URL

    # Regression check for legacy defect where PAPER_BASE_URL == LIVE_BASE_URL
    assert paper_prof.rest_base_url == PAPER_LOCAL_REST_BASE_URL
    assert paper_prof.rest_base_url != live_prof.rest_base_url
    assert resolve_base_url(paper=True) != resolve_base_url(paper=False)

    assert sandbox_prof.rest_base_url == SANDBOX_TEST_BASE_URL
    assert sandbox_prof.market_ws_url == "wss://sandbox-aliceblue.example/NorenWS"
    assert (
        sandbox_prof.order_ws_url
        == "wss://sandbox-aliceblue.example/open-api/order-notify/websocket"
    )


def test_environment_cross_host_fail_closed_guards() -> None:
    # Sandbox without explicit custom_rest_url fails closed (no public retail sandbox host exists)
    with pytest.raises(ContractError, match="no public retail sandbox"):
        resolve_endpoint_profile("sandbox")

    # Paper and sandbox must NEVER point at live Aliceblue hosts
    for live_url in (
        "https://a3.aliceblueonline.com",
        "https://ant.aliceblueonline.com",
        "https://v2api.aliceblueonline.com",
        "wss://ws1.aliceblueonline.com/NorenWS",
    ):
        with pytest.raises(ContractError, match="forbidden from targeting live host"):
            validate_environment_url("paper", live_url)
        with pytest.raises(ContractError, match="forbidden from targeting live host"):
            validate_environment_url("sandbox", live_url)

    # Live must NEVER point at paper/sandbox or third-party hosts
    with pytest.raises(ContractError, match="official Aliceblue production hosts"):
        validate_environment_url("live", PAPER_LOCAL_REST_BASE_URL)
    with pytest.raises(ContractError, match="official Aliceblue production hosts"):
        validate_environment_url("live", SANDBOX_TEST_BASE_URL)

    # Conflicting paper flag and environment token
    with pytest.raises(ContractError, match="Conflicting environment config"):
        parse_aliceblue_environment("live", paper=True)
    with pytest.raises(ContractError, match="Conflicting environment config"):
        parse_aliceblue_environment("paper", paper=False)


def test_sso_url_callback_and_sha256_checksum() -> None:
    sso_url = build_sso_login_url(DEMO_APP_CODE, environment="live")
    assert sso_url == f"https://ant.aliceblueonline.com/?appcode={DEMO_APP_CODE}"

    uid, acode = extract_sso_callback_params(
        f"https://strategy.example/callback?authCode={DEMO_AUTH_CODE}&userId={DEMO_USER_ID}"
    )
    assert uid == DEMO_USER_ID
    assert acode == DEMO_AUTH_CODE

    expected_hex = hashlib.sha256(
        f"{DEMO_USER_ID}{DEMO_AUTH_CODE}{DEMO_API_SECRET}".encode()
    ).hexdigest()
    actual_hex = compute_aliceblue_checksum(
        user_id=uid,
        auth_code=acode,
        api_secret=DEMO_API_SECRET,
    )
    assert actual_hex == expected_hex


def test_bearer_jwt_header_and_rejection_of_legacy_space_token() -> None:
    kwargs = {"user_session": DEMO_USER_SESSION, "user_id": DEMO_USER_ID}
    binding = extract_aliceblue_credentials(kwargs)
    assert kwargs == {}

    headers = build_aliceblue_headers(binding)
    assert headers["Authorization"] == f"Bearer {DEMO_USER_SESSION}"
    assert headers["Content-Type"] == "application/json"

    # Reject legacy V1 'Bearer <username> <session_id>' space-delimited token
    legacy_kwargs = {"user_session": "912444 legacySessionToken123"}
    legacy_binding = extract_aliceblue_credentials(legacy_kwargs)
    with pytest.raises(ContractError, match="without spaces"):
        build_aliceblue_headers(legacy_binding)

    # Reject expired JWT session offline (EC087)
    expired_jwt = _make_jwt(1_700_000_000)
    assert is_session_expired(expired_jwt, now_utc=datetime(2026, 12, 10, tzinfo=UTC)) is True
    exp_binding = extract_aliceblue_credentials({"user_session": expired_jwt})
    with pytest.raises(ContractError, match="expired"):
        build_aliceblue_headers(exp_binding)


def test_noren_ws_double_sha256_susertoken_and_order_ws_payload() -> None:
    first = hashlib.sha256(DEMO_USER_SESSION.encode("utf-8")).hexdigest()
    expected_susertoken = hashlib.sha256(first.encode("utf-8")).hexdigest()
    assert compute_noren_ws_susertoken(DEMO_USER_SESSION) == expected_susertoken

    noren_frame = build_noren_ws_connect_payload(
        client_id=DEMO_USER_ID,
        user_session=DEMO_USER_SESSION,
    )
    assert noren_frame == {
        "susertoken": expected_susertoken,
        "t": "c",
        "actid": f"{DEMO_USER_ID}_API",
        "uid": f"{DEMO_USER_ID}_API",
        "source": "API",
    }

    order_frame = build_order_ws_subscribe_payload(
        order_token="ord_tok_demo_912444",
        user_id=DEMO_USER_ID,
    )
    assert order_frame == {
        "orderToken": "ord_tok_demo_912444",
        "userId": DEMO_USER_ID,
    }


def test_bhs01_ssrf_live_host_whitelist_path_traversal_and_jwt_redaction() -> None:
    from bt_api_aliceblue._url_security import normalize_aliceblue_request_path
    from bt_api_aliceblue.errors import redact_aliceblue_sensitive_data

    scheme = "https"
    third_party = f"{scheme}://untrusted-gateway.example"
    with pytest.raises(ContractError, match="official Aliceblue production hosts"):
        validate_environment_url("live", third_party)
    with pytest.raises(ContractError, match="official Aliceblue production hosts"):
        resolve_endpoint_profile("live", custom_rest_url=third_party)

    meta_ip = ".".join(("169", "254", "169", "254"))
    lan_ip = ".".join(("10", "0", "0", "12"))
    for unsafe_target in (
        f"{scheme}://{meta_ip}",
        f"{scheme}://[::ffff:{meta_ip}]",
        f"{scheme}://{lan_ip}",
        f"{scheme}://acct:pw@sandbox-aliceblue.example",
        f"{SANDBOX_TEST_BASE_URL}?leak=1",
        f"{SANDBOX_TEST_BASE_URL}#frag",
    ):
        with pytest.raises(ContractError):
            validate_environment_url("sandbox", unsafe_target)

    assert normalize_aliceblue_request_path("open-api/od/v1/profile") == "/open-api/od/v1/profile"
    for bad_path in (
        "//untrusted.example/steal",
        f"{scheme}://untrusted.example/steal",
        "/open-api/od/v1/orders/../../admin",
        "/open-api/od/v1/%2e%2e/admin",
        "/open-api/od/v1/orders\\placeorder",
        "/open-api/od/v1/orders/placeorder?bypass=1",
        "/open-api/od/v1/profile#frag",
    ):
        with pytest.raises(ContractError):
            normalize_aliceblue_request_path(bad_path)

    leaked = f"Upstream gateway rejected token {DEMO_USER_SESSION} and Bearer secretOpaqueTok99"
    scrubbed = redact_aliceblue_sensitive_data(leaked)
    assert DEMO_USER_SESSION not in scrubbed
    assert "secretOpaqueTok99" not in scrubbed
    assert "***REDACTED***" in scrubbed


def test_ocr01_fqdn_trailing_dot_cgnat_6to4_pre_strip_ctrl_and_jwt_exp_bounds() -> None:
    from bt_api_aliceblue._url_security import normalize_aliceblue_request_path
    from bt_api_aliceblue.environment import is_live_aliceblue_host

    scheme = "https"
    # 1. Trailing FQDN root dot (`a3.aliceblueonline.com.`) MUST still be recognized as live host
    #    and rejected on sandbox/paper/live!
    assert is_live_aliceblue_host("a3.aliceblueonline.com.") is True
    with pytest.raises(ContractError, match="forbidden from targeting live host"):
        validate_environment_url("sandbox", f"{scheme}://a3.aliceblueonline.com.")
    with pytest.raises(ContractError, match="forbidden from targeting live host"):
        validate_environment_url("paper", f"{scheme}://ant.aliceblueonline.com.")
    with pytest.raises(ContractError, match="Trailing FQDN dot"):
        validate_environment_url("sandbox", f"{SANDBOX_TEST_BASE_URL}.")

    # 2. CGNAT (100.64.0.0/10), Benchmarking (198.18.0.0/15), and 6to4 IPv6 tunnels blocked
    cgnat_ip = ".".join(("100", "64", "0", "1"))
    bench_ip = ".".join(("198", "18", "0", "5"))
    sixtofour_meta = ":".join(("2002", "a9fe", "a9fe", "", "1"))
    sixtofour_lan = ":".join(("2002", "0a00", "0001", "", "1"))
    for tunnel_url in (
        f"{scheme}://{cgnat_ip}",
        f"{scheme}://{bench_ip}",
        f"{scheme}://[{sixtofour_meta}]",
        f"{scheme}://[{sixtofour_lan}]",
    ):
        with pytest.raises(ContractError):
            validate_environment_url("sandbox", tunnel_url)

    # 3. Control characters at leading/trailing positions MUST fail closed BEFORE .strip()
    with pytest.raises(ContractError, match="control characters"):
        validate_environment_url("sandbox", f"{SANDBOX_TEST_BASE_URL}\r\n")
    with pytest.raises(ContractError, match="control characters"):
        normalize_aliceblue_request_path("/open-api/od/v1/profile\r\n")
    with pytest.raises(ContractError, match="control characters"):
        compute_aliceblue_checksum(
            user_id=f"{DEMO_USER_ID}\r\n",
            auth_code=DEMO_AUTH_CODE,
            api_secret=DEMO_API_SECRET,
        )
    with pytest.raises(ContractError, match="control characters"):
        build_sso_login_url(f"{DEMO_APP_CODE}\n", environment="live")
    with pytest.raises(ContractError):
        compute_noren_ws_susertoken("912444 legacy_space_tok")

    # 4. SSO callback rejects non-HTTP(S) schemes, userinfo, and URL #fragments (RFC 6749 §3.1.2)
    at_sign = "@"
    for bad_cb in (
        f"ftp://strategy.example/cb?authCode={DEMO_AUTH_CODE}&userId={DEMO_USER_ID}",
        f"{scheme}://usr:pwd{at_sign}strategy.example/cb?authCode={DEMO_AUTH_CODE}&userId={DEMO_USER_ID}",
        f"{scheme}://strategy.example/cb?authCode={DEMO_AUTH_CODE}&userId={DEMO_USER_ID}#frag",
    ):
        with pytest.raises(ContractError):
            extract_sso_callback_params(bad_cb)

    # 5. Huge / non-positive / invalid JWT `exp` claims fail closed as expired without OverflowError
    for bad_exp in (999_999_999_999_999_999, -10, 0):
        bad_jwt = _make_jwt(bad_exp)
        assert is_session_expired(bad_jwt, now_utc=datetime(2026, 12, 10, tzinfo=UTC)) is True


def test_ocr03_03_double_encoding_scheme_split_strict_env_path_template_jwt_cap_and_redaction() -> (
    None
):
    from bt_api_aliceblue._url_security import normalize_aliceblue_request_path
    from bt_api_aliceblue.auth import MAX_JWT_TOKEN_CHARS, decode_jwt_exp_utc
    from bt_api_aliceblue.errors import redact_aliceblue_sensitive_data, redact_aliceblue_value
    from bt_api_aliceblue.exchange_data import AliceBlueExchangeDataStock

    # 1. Multi-encoded path traversal (%252e%252e, %252f, %255c) blocked in paths & base URLs
    for nested_bad in (
        "/open-api/od/v1/%252e%252e/admin",
        "/open-api/od/v1/%25252e%25252e/admin",
        "/open-api/od/v1/orders%252f..%252fadmin",
        "/open-api/od/v1/orders%255cplaceorder",
        "/restpy/static/contract_master/{exchange}.csv",
    ):
        with pytest.raises(ContractError):
            normalize_aliceblue_request_path(nested_bad)

    with pytest.raises(ContractError):
        validate_environment_url("sandbox", f"{SANDBOX_TEST_BASE_URL}/%252e%252e/admin")

    # 2. Scheme category enforcement: REST rejects wss://, WS rejects https://
    with pytest.raises(ContractError, match="HTTP\\(S\\) URL"):
        resolve_endpoint_profile("sandbox", custom_rest_url="wss://sandbox-aliceblue.example")
    with pytest.raises(ContractError, match="WS\\(S\\) URL"):
        resolve_endpoint_profile(
            "sandbox",
            custom_rest_url=SANDBOX_TEST_BASE_URL,
            custom_ws_url=SANDBOX_TEST_BASE_URL,
        )

    # Paper with explicit custom_rest_url derives matching WS/portal/contract URLs
    paper_custom = resolve_endpoint_profile(
        "paper", custom_rest_url="https://mock-aliceblue.example"
    )
    assert paper_custom.rest_base_url == "https://mock-aliceblue.example"
    assert paper_custom.market_ws_url == "wss://mock-aliceblue.example/NorenWS"
    assert paper_custom.contract_master_base_url == "https://mock-aliceblue.example"

    # 3. Strict parse_aliceblue_environment rejects blank string, bool, and non-bool `paper`
    for bad_env in ("", "   ", "live\r\n", True, False):
        with pytest.raises(ContractError):
            parse_aliceblue_environment(bad_env)  # type: ignore[arg-type]
    for bad_paper in ("false", "true", 1, 0):
        with pytest.raises(ContractError):
            parse_aliceblue_environment(None, paper=bad_paper)  # type: ignore[arg-type]

    # 4. get_rest_path rejects unexpanded `{exchange}` placeholders & segment traversal
    ex_data = AliceBlueExchangeDataStock(environment="paper")
    assert (
        ex_data.get_rest_path("get_contract_master_csv", exchange="NSE")
        == "/restpy/static/contract_master/NSE.csv"
    )
    with pytest.raises(ContractError, match="Unexpanded"):
        ex_data.get_rest_path("get_contract_master_csv")
    for bad_seg in ("../etc", "NSE/../../secret", "NSE%2e%2e", "NSE?leak=1", "", True):
        with pytest.raises(ContractError):
            ex_data.get_rest_path("get_contract_master_csv", exchange=bad_seg)

    # 5. Oversized (> 16 KiB) JWT fails closed as expired immediately without Base64 DoS
    giant_jwt = "eyJhbGciOiJSUzI1NiJ9." + ("A" * (MAX_JWT_TOKEN_CHARS + 100)) + ".sig"
    assert decode_jwt_exp_utc(giant_jwt) == datetime(1970, 1, 1, tzinfo=UTC)
    assert is_session_expired(giant_jwt, now_utc=datetime(2026, 12, 10, tzinfo=UTC)) is True

    # 6. Extended redaction stops before `#`, `;`, `)`, `]` and scrubs `secret_key`
    leaked_line = (
        "(secret_key=myTopSecret999; appCode=app_abc_123#frag) "
        "[checkSum:chk_xyz_789] userSession=sess_999"
    )
    scrubbed_line = redact_aliceblue_sensitive_data(leaked_line)
    assert "myTopSecret999" not in scrubbed_line
    assert "app_abc_123" not in scrubbed_line
    assert "chk_xyz_789" not in scrubbed_line
    assert "sess_999" not in scrubbed_line
    assert "#frag)" in scrubbed_line
    assert "]" in scrubbed_line
    assert redact_aliceblue_value({"secret_key": "s3cr3t"}) == {"secret_key": "***REDACTED***"}
