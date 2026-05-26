from bt_api_aliceblue.transport import AliceBlueTransportConfig, build_request_context


def test_transport_config_uses_timeout_and_base_url() -> None:
    config = AliceBlueTransportConfig(
        base_url="https://ant.aliceblueonline.com/rest/AliceBlueAPIService", timeout_sec=12.5
    )

    assert config.base_url == "https://ant.aliceblueonline.com/rest/AliceBlueAPIService"
    assert config.timeout_sec == 12.5


def test_build_request_context_combines_method_path_headers_and_timeout() -> None:
    context = build_request_context(
        method="GET",
        path="/api/limits/getRmsLimits",
        headers={"Authorization": "Bearer demo-user demo-session"},
        timeout_sec=8.0,
    )

    assert context["method"] == "GET"
    assert context["path"] == "/api/limits/getRmsLimits"
    assert context["headers"]["Authorization"] == "Bearer demo-user demo-session"
    assert context["timeout_sec"] == 8.0
