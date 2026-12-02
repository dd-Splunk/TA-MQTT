import json
import os
import sys
from unittest import mock

import pytest

sys.path.insert(
    0, os.path.join(os.path.dirname(__file__), "..", "package", "bin", "input_module")
)
import mqtt_subscriber as ms  # noqa: E402


class FakeHelper:
    def __init__(self):
        self.logs = []

    def _log(self, level, msg):
        self.logs.append((level, msg))

    def log_debug(self, msg):
        self._log("debug", msg)

    def log_info(self, msg):
        self._log("info", msg)

    def log_warning(self, msg):
        self._log("warning", msg)

    def log_error(self, msg):
        self._log("error", msg)


def make_writer(helper=None, **kw):
    params = dict(
        helper=helper or FakeHelper(),
        endpoint="https://localhost:8088/services/collector/event",
        token="tok",
        verify_tls=True,
        batch_max_events=3,
        batch_max_bytes=10_000,
        flush_interval_ms=250,
        retry_max_attempts=3,
        retry_backoff_ms=1,
        sourcetype="mqtt:message",
        index="main",
    )
    params.update(kw)
    return ms._HecBatchWriter(**params)


def event(topic="a/b/dev1/telemetry", payload="x"):
    return {"topic": topic, "payload": payload, "broker": "b1"}


def test_decode_payload_variants():
    assert ms._decode_payload(b"")["payload"] == ""
    assert ms._decode_payload(b"hi")["payload"] == "hi"
    bad = ms._decode_payload(b"\xff\xfe")
    assert bad["payload_decode_fallback"] is True
    assert bad["payload_base64"] == "//4="


def test_parse_json_object():
    assert ms._parse_json_object('{"a": 1}') == {"a": 1}
    assert ms._parse_json_object("[1]") is None
    assert ms._parse_json_object("{bad}") is None
    assert ms._parse_json_object(None) is None


def test_enrich_envelope_cim():
    out = ms._enrich_envelope_cim(
        {"topic": "home/devices/dev1/telemetry", "broker": "b1"}
    )
    assert out["dvc"] == out["src"] == "dev1"
    assert out["action"] == out["mqtt_message_type"] == "telemetry"
    assert out["app"] == "b1" and out["transport"] == "mqtt"
    assert "dvc" not in ms._enrich_envelope_cim({"topic": "a/b"})


def test_hec_event_parts():
    body, env = ms._hec_event_parts(event(payload='{"t": 5}'))
    assert body == {"t": 5}
    assert env["mqtt_payload"] == '{"t": 5}' and "payload" not in env
    raw = event(payload="plain")
    assert ms._hec_event_parts(raw) == (raw, None)


def test_parse_interval_and_port():
    assert ms._parse_interval("45") == 45.0
    assert ms._parse_interval("2.5") == 2.5
    for bad in ("-1", "0", "*/5 * * * *", None, "nan"):
        assert ms._parse_interval(bad) == ms._DEFAULT_RECONNECT_INTERVAL_SECS
    assert ms._parse_port("1883") == 1883
    for bad in ("0", "70000", "x"):
        with pytest.raises(ValueError):
            ms._parse_port(bad)


def test_get_input_stanza_name_raises_when_missing():
    helper = mock.Mock()
    helper.get_input_stanza_names.return_value = []
    with pytest.raises(RuntimeError):
        ms._get_input_stanza_name(helper)
    helper.get_input_stanza_names.return_value = "in1"
    assert ms._get_input_stanza_name(helper) == "in1"


def test_validate_hec_endpoint():
    assert ms._validate_hec_endpoint(" https://h:8088/x ") == "https://h:8088/x"
    for bad in ("", "ftp://h", "https://", "https://u:p@h/x"):
        with pytest.raises(ValueError):
            ms._validate_hec_endpoint(bad)
    with mock.patch.object(ms, "_insecure_tls_allowed", return_value=False):
        with pytest.raises(ValueError):
            ms._validate_hec_endpoint("http://h:8088/x")
    with mock.patch.object(ms, "_insecure_tls_allowed", return_value=True):
        assert ms._validate_hec_endpoint("http://h:8088/x")


def test_batch_by_event_count():
    w = make_writer()
    posts = []
    w._post = posts.append
    for _ in range(3):
        w.write(event(), "h", 1883)
    assert len(posts) == 1
    assert posts[0].count(b"\n") == 3
    assert w.events_sent == 3 and w.events_failed == 0


def test_batch_by_byte_limit():
    w = make_writer(batch_max_events=100, batch_max_bytes=600)
    posts = []
    w._post = posts.append
    for _ in range(6):
        w.write(event(payload="y" * 100), "h", 1883)
    assert len(posts) >= 2
    assert all(len(p) <= 700 for p in posts)


def test_time_flush_on_quiet_topic():
    w = make_writer(flush_interval_ms=50)
    posts = []
    w._post = posts.append
    w.write(event(), "h", 1883)
    assert w.flush(force=False) is False
    future = w._last_flush_monotonic + 1
    with mock.patch.object(ms.time, "monotonic", return_value=future):
        assert w.flush(force=False) is True
    assert len(posts) == 1 and w.events_sent == 1


def test_failed_batch_is_retried_then_counted_sent():
    w = make_writer()
    calls = {"n": 0}

    def flaky(payload):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")

    w._post = flaky
    for _ in range(3):
        w.write(event(), "h", 1883)
    assert w.events_sent == 0 and w.events_failed == 0  # not counted until delivered
    w._pending[0].next_attempt = 0
    w.flush(force=False)
    assert w.events_sent == 3 and w.events_failed == 0 and not w._pending


def test_retries_exhausted_counts_failed():
    w = make_writer(retry_max_attempts=2)
    w._post = mock.Mock(side_effect=RuntimeError("down"))
    for _ in range(3):
        w.write(event(), "h", 1883)
    w._pending[0].next_attempt = 0
    w.flush(force=False)
    assert w.events_failed == 3 and w.events_sent == 0 and not w._pending


def test_retry_buffer_is_bounded():
    w = make_writer(retry_max_attempts=10, batch_max_events=1)
    w._post = mock.Mock(side_effect=RuntimeError("down"))
    with mock.patch.object(ms, "_MAX_PENDING_RETRY_BYTES", 500):
        for _ in range(30):
            w.write(event(payload="z" * 100), "h", 1883)
    assert w.events_failed > 0
    assert len(w._pending) < 30


def test_close_drops_undelivered_and_does_not_hang():
    w = make_writer(retry_max_attempts=1000)
    w._post = mock.Mock(side_effect=RuntimeError("down"))
    w.write(event(), "h", 1883)
    with mock.patch.object(ms, "_CLOSE_DRAIN_TIMEOUT_SECS", 0.05), mock.patch.object(
        ms.time, "sleep"
    ):
        w.close()
    assert w.events_failed == 1 and not w._pending
    w.close()  # idempotent


def test_insecure_context_disables_verification():
    ctx = make_writer(verify_tls=False)._build_ssl_context()
    assert ctx.verify_mode == ms.ssl.CERT_NONE and ctx.check_hostname is False
    assert make_writer()._build_ssl_context().verify_mode == ms.ssl.CERT_REQUIRED
    assert make_writer(endpoint="http://h/x")._build_ssl_context() is None


def test_hec_line_is_valid_json():
    line = make_writer()._build_hec_payload_line(event(payload='{"a":1}'), "h", 1883)
    parsed = json.loads(line)
    assert parsed["event"] == {"a": 1} and parsed["fields"]["dvc"] == "dev1"
