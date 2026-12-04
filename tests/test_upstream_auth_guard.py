"""Gateway denial pages must not be read as "this account's session died".

`known_request_anomaly` feeds `_classify_error`, which maps a bare 401 to
``session_dead``.  A reverse proxy that rejects at the auth plugin layer answers
with an HTML page that has no business envelope, so that mapping would disable
every account in the pool at once.
"""
from admin.upstream_auth_guard import known_request_anomaly

OPENRESTY_401 = (
    "<html>\r\n<head><title>401 Authorization Required</title></head>\r\n"
    "<body>\r\n<center><h1>401 Authorization Required</h1></center>\r\n"
    "<hr><center>openresty</center>\r\n</body>\r\n</html>\r\n"
)


def test_gateway_html_denial_is_request_anomaly():
    assert known_request_anomaly(401, OPENRESTY_401) is True
    assert known_request_anomaly(
        403, "<!DOCTYPE html><html><title>403 Forbidden</title></html>") is True
    assert known_request_anomaly(
        401, "<html><body>Powered by APISIX</body></html>") is True


def test_business_json_401_keeps_failing_as_session_loss():
    assert known_request_anomaly(401, '{"code":12153,"msg":"token expired"}') is False
    assert known_request_anomaly(403, '{"code":40300,"msg":"forbidden"}') is False


def test_html_without_gateway_marker_is_not_an_anomaly():
    assert known_request_anomaly(401, "<html><body>something went wrong</body></html>") is False


def test_non_auth_status_and_empty_body_stay_false():
    assert known_request_anomaly(200, OPENRESTY_401) is False
    assert known_request_anomaly(401, "") is False


def test_existing_rules_are_unchanged():
    assert known_request_anomaly(401, '{"message":"not_found"}') is True
    assert known_request_anomaly(401, '{"code":10085}') is True
    assert known_request_anomaly(403, '{"msg":"请求头不合法"}') is True
