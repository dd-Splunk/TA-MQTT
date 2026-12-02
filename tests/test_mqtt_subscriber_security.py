"""
Unit tests for the TA-MQTT input module security hardening.

Run from the repository root (stdlib only, no Splunk required):

    python3 -m unittest discover -s tests -v

paho-mqtt and solnlib are stubbed when they are not importable, so the
tests do not need a ``ucc-gen build``.
"""

from __future__ import annotations

import os
import ssl
import sys
import tempfile
import types
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT / "package" / "bin"))


def _install_paho_stub() -> None:
    try:
        import paho.mqtt.client  # noqa: F401
        return
    except ImportError:
        pass
    paho = types.ModuleType("paho")
    paho_mqtt = types.ModuleType("paho.mqtt")
    paho_client = types.ModuleType("paho.mqtt.client")
    paho_client.MQTT_ERR_SUCCESS = 0
    paho_client.MQTTv311 = 4
    paho_client.CallbackAPIVersion = SimpleNamespace(VERSION2=2)
    paho_client.Client = object
    paho.mqtt = paho_mqtt
    paho_mqtt.client = paho_client
    sys.modules.update(
        {"paho": paho, "paho.mqtt": paho_mqtt, "paho.mqtt.client": paho_client}
    )


_install_paho_stub()

from input_module import mqtt_subscriber as ms  # noqa: E402


class _Helper:
    def __init__(self, session_key="test-session"):
        self.context_meta = {"session_key": session_key}
        self.messages = []

    def log_info(self, msg):
        self.messages.append(("info", msg))

    def log_warning(self, msg):
        self.messages.append(("warning", msg))

    def log_error(self, msg):
        self.messages.append(("error", msg))

    def log_debug(self, msg):
        self.messages.append(("debug", msg))


def _definition(**params):
    base = {
        "broker": "local",
        "topic": "sensors/+/temp",
        "qos": "0",
        "interval": "30",
        "batch_mode": "1",
        "hec_endpoint": "https://localhost:8088/services/collector/event",
        "hec_token": "",
        "hec_verify_tls": "1",
    }
    base.update(params)
    return SimpleNamespace(parameters=base)


class HecEndpointValidationTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(ms, "_insecure_tls_allowed", return_value=False)
        self.insecure = patcher.start()
        self.addCleanup(patcher.stop)

    def test_https_accepted(self):
        url = "https://hec.example.com:8088/services/collector/event"
        self.assertEqual(ms._validate_hec_endpoint(f"  {url} "), url)

    def test_http_rejected_without_insecure_mode(self):
        with self.assertRaisesRegex(ValueError, "https://"):
            ms._validate_hec_endpoint("http://localhost:8088/services/collector")

    def test_http_allowed_with_insecure_mode(self):
        self.insecure.return_value = True
        ms._validate_hec_endpoint("http://localhost:8088/services/collector")

    def test_other_schemes_rejected(self):
        for url in ("file:///etc/passwd", "ftp://host/x", "gopher://host", "localhost:8088"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                ms._validate_hec_endpoint(url)

    def test_embedded_credentials_rejected_without_echo(self):
        url = "https://user:s3cr3t@hec.example.com/services/collector"
        with self.assertRaises(ValueError) as ctx:
            ms._validate_hec_endpoint(url)
        self.assertNotIn("s3cr3t", str(ctx.exception))
        with self.assertRaises(ValueError):
            ms._validate_hec_endpoint("https://user@hec.example.com/")

    def test_malformed_rejected(self):
        for url in (
            "",
            "https://",
            "https:///path",
            "https://host:99999/",
            "https://host/ path",
            "https://host/\r\nX-Injected: 1",
            "https://host/collector#frag",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                ms._validate_hec_endpoint(url)


class ValidateInputTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(ms, "_insecure_tls_allowed", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_encrypted_token_placeholder_accepted(self):
        ms.validate_input(_Helper(), _definition(hec_token="******"))
        ms.validate_input(_Helper(), _definition(hec_token="********"))

    def test_real_token_accepted_and_bad_token_rejected(self):
        ms.validate_input(_Helper(), _definition(hec_token="test-hec-token-not-a-secret"))
        with self.assertRaisesRegex(ValueError, "HEC Token"):
            ms.validate_input(_Helper(), _definition(hec_token="bad token!"))

    def test_insecure_hec_endpoint_rejected(self):
        with self.assertRaises(ValueError):
            ms.validate_input(
                _Helper(), _definition(hec_endpoint="http://evil.example.com/collector")
            )

    def test_hec_ca_file_must_exist(self):
        with self.assertRaisesRegex(ValueError, "absolute"):
            ms.validate_input(_Helper(), _definition(hec_ca_file="relative/ca.pem"))
        with self.assertRaisesRegex(ValueError, "does not exist"):
            ms.validate_input(_Helper(), _definition(hec_ca_file="/nonexistent/ca.pem"))
        with tempfile.NamedTemporaryFile(suffix=".pem") as tmp:
            ms.validate_input(_Helper(), _definition(hec_ca_file=tmp.name))


class PlaintextCredentialPolicyTests(unittest.TestCase):
    def test_anonymous_or_tls_is_always_allowed(self):
        with mock.patch.object(ms, "_plaintext_credentials_allowed", return_value=False):
            self.assertFalse(ms._check_plaintext_credentials("", use_tls=False))
            self.assertFalse(ms._check_plaintext_credentials("user", use_tls=True))

    def test_plaintext_credentials_refused_by_default(self):
        with mock.patch.object(ms, "_plaintext_credentials_allowed", return_value=False):
            with self.assertRaisesRegex(ValueError, "allow_plaintext_credentials"):
                ms._check_plaintext_credentials("user", use_tls=False)

    def test_plaintext_credentials_allowed_explicitly(self):
        with mock.patch.object(ms, "_plaintext_credentials_allowed", return_value=True):
            self.assertTrue(ms._check_plaintext_credentials("user", use_tls=False))


class CimEnrichmentTests(unittest.TestCase):
    def test_well_formed_segments_promoted(self):
        fields = ms._enrich_envelope_cim({"topic": "site/plant/dev01/telemetry", "broker": "b1"})
        self.assertEqual(fields["dvc"], "dev01")
        self.assertEqual(fields["src"], "dev01")
        self.assertEqual(fields["action"], "telemetry")
        self.assertEqual(fields["app"], "b1")

    def test_untrusted_segments_not_promoted(self):
        for topic in (
            "a/b/ｄｅｖ/act ion",
            "a/b/" + "x" * 65 + "/" + "y" * 65,
            "a/b/dev 1/action=allowed",
            "a/b/d\u0661v/\u202eabc",
        ):
            with self.subTest(topic=topic):
                fields = ms._enrich_envelope_cim({"topic": topic})
                self.assertNotIn("dvc", fields)
                self.assertNotIn("action", fields)

    def test_event_size_estimate_counts_fallback_copies(self):
        payload = b"\xff" * 100
        event = {"topic": "t", **ms._decode_payload(payload)}
        self.assertGreaterEqual(ms._estimate_event_bytes(event), 100 + 133)


class TlsTempFileTests(unittest.TestCase):
    _CFG = {
        "use_tls": "1",
        "skip_verify": "0",
        "client_cert": "test-client-cert-placeholder",
        "client_key": "test-client-key-placeholder",
    }

    def _build(self, side_effect=None, seen=None):
        seen = {} if seen is None else seen

        def fake_load_cert_chain(_ctx, certfile, keyfile):
            seen["cert"], seen["key"] = certfile, keyfile
            seen["key_existed"] = os.path.exists(keyfile)
            if side_effect:
                raise side_effect

        with mock.patch.object(ssl.SSLContext, "load_cert_chain", fake_load_cert_chain), \
                mock.patch.object(ssl.SSLContext, "load_default_certs"):
            setup = ms._TLSSetup(dict(self._CFG))
            try:
                setup.__enter__()
            finally:
                remaining = list(setup._tmp_files)
                setup.__exit__(None, None, None)
        return seen, remaining

    def test_key_file_removed_after_successful_load(self):
        seen, remaining = self._build()
        self.assertTrue(seen["key_existed"])
        self.assertFalse(os.path.exists(seen["key"]))
        self.assertFalse(os.path.exists(seen["cert"]))
        self.assertEqual(remaining, [])

    def test_key_file_removed_when_load_fails(self):
        seen = {}
        with self.assertRaises(ssl.SSLError):
            self._build(side_effect=ssl.SSLError("bad key"), seen=seen)
        self.assertTrue(seen["key_existed"])
        self.assertFalse(os.path.exists(seen["key"]))
        self.assertFalse(os.path.exists(seen["cert"]))

    def test_masked_client_key_rejected(self):
        cfg = dict(self._CFG, client_key="******")
        with mock.patch.object(ssl.SSLContext, "load_default_certs"):
            with self.assertRaisesRegex(ValueError, "masked"):
                ms._TLSSetup(cfg).__enter__()


class _ConfStanzaNotExist(Exception):
    pass


class _ConfManagerError(Exception):
    pass


class _CredentialNotExist(Exception):
    pass


def _solnlib_stub(stanza=None, error=None):
    calls = {}

    class _Conf:
        def get(self, name):
            calls["stanza"] = name
            if error:
                raise error
            return dict(stanza)

    class _ConfManager:
        def __init__(self, session_key, app, **kwargs):
            calls["session_key"] = session_key
            calls["app"] = app
            calls.update(kwargs)

        def get_conf(self, name):
            calls["conf"] = name
            return _Conf()

    conf_manager = types.ModuleType("solnlib.conf_manager")
    conf_manager.ConfManager = _ConfManager
    conf_manager.ConfStanzaNotExistException = _ConfStanzaNotExist
    conf_manager.ConfManagerException = _ConfManagerError
    conf_manager.CredentialNotExistException = _CredentialNotExist
    solnlib = types.ModuleType("solnlib")
    solnlib.conf_manager = conf_manager
    return {"solnlib": solnlib, "solnlib.conf_manager": conf_manager}, calls


class BrokerConfigDecryptionTests(unittest.TestCase):
    def test_reads_through_ucc_credential_realm(self):
        modules, calls = _solnlib_stub(
            stanza={
                "host": "broker",
                "password": "clear-from-storage",
                "client_key": "",
                "eai:appName": "TA-MQTT",
                "eai:access": {},
            }
        )
        with mock.patch.dict(sys.modules, modules):
            cfg = ms._get_broker_config(_Helper(), "local")
        self.assertEqual(
            calls["realm"], "__REST_CREDENTIAL__#TA-MQTT#configs/conf-ta_mqtt_mqtt_broker"
        )
        self.assertEqual(calls["conf"], "ta_mqtt_mqtt_broker")
        self.assertEqual(calls["stanza"], "local")
        self.assertEqual(cfg["password"], "clear-from-storage")
        self.assertNotIn("eai:appName", cfg)

    def test_mask_is_never_returned(self):
        modules, _ = _solnlib_stub(stanza={"host": "broker", "password": "******"})
        with mock.patch.dict(sys.modules, modules):
            with self.assertRaisesRegex(RuntimeError, "masked"):
                ms._get_broker_config(_Helper(), "local")

    def test_missing_credential_reported(self):
        modules, _ = _solnlib_stub(error=_CredentialNotExist("x"))
        with mock.patch.dict(sys.modules, modules):
            with self.assertRaisesRegex(RuntimeError, "credential storage"):
                ms._get_broker_config(_Helper(), "local")

    def test_missing_stanza_reported(self):
        modules, _ = _solnlib_stub(error=_ConfStanzaNotExist("x"))
        with mock.patch.dict(sys.modules, modules):
            with self.assertRaisesRegex(ValueError, "not found"):
                ms._get_broker_config(_Helper(), "local")


class RuntimeHecTokenTests(unittest.TestCase):
    def test_token_not_written_back_to_inputs_conf(self):
        helper = _Helper()
        with mock.patch.object(ms, "_lookup_hec_token", return_value="live-token"), \
                mock.patch.object(ms, "_create_hec_token") as create:
            token = ms._ensure_runtime_hec_token(helper, "in1", "main", "mqtt:message", "******")
        self.assertEqual(token, "live-token")
        create.assert_not_called()
        self.assertFalse(hasattr(ms, "_persist_input_hec_token"))
        self.assertTrue(all("live-token" not in msg for _, msg in helper.messages))


class _FakeResponse:
    def __init__(self, status, body):
        self._status = status
        self._body = body

    def getcode(self):
        return self._status

    def read(self, _size=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def _writer(endpoint="https://hec.example.com:8088/services/collector", **kwargs):
    params = dict(
        helper=_Helper(),
        endpoint=endpoint,
        token="tok",
        verify_tls=True,
        batch_max_events=10,
        batch_max_bytes=10_000,
        flush_interval_ms=1000,
        retry_max_attempts=1,
        retry_backoff_ms=1,
        sourcetype="mqtt:message",
        index="main",
    )
    params.update(kwargs)
    with mock.patch.object(ms, "_splunk_ca_file", return_value=None):
        return ms._HecBatchWriter(**params)


class HecWriterTests(unittest.TestCase):
    def test_redirects_are_refused(self):
        handler = ms._NoRedirectHandler()
        self.assertIsNone(
            handler.redirect_request(None, None, 302, "Found", {}, "https://evil/")
        )
        writer = _writer()
        self.assertTrue(
            any(isinstance(h, ms._NoRedirectHandler) for h in writer._opener.handlers)
        )

    def test_error_logs_do_not_echo_response_body(self):
        writer = _writer()
        secret_body = b'{"code": 6, "text": "' + b"A" * 500 + b'", "data": "event-data"}'
        writer._opener = mock.Mock()
        writer._opener.open.return_value = _FakeResponse(200, secret_body)
        with self.assertRaises(RuntimeError) as ctx:
            writer._send_payload(b"{}", 1)
        self.assertNotIn("event-data", str(ctx.exception))
        self.assertLess(len(str(ctx.exception)), 300)

        writer._opener.open.return_value = _FakeResponse(503, b"echoed event-data")
        with self.assertRaises(RuntimeError) as ctx:
            writer._send_payload(b"{}", 1)
        self.assertNotIn("event-data", str(ctx.exception))

    def test_http_error_status_reported_without_body(self):
        writer = _writer()
        error = urllib.error.HTTPError(
            "https://hec", 302, "Found", {}, mock.Mock(read=lambda *a: b"event-data")
        )
        writer._opener = mock.Mock()
        writer._opener.open.side_effect = error
        with self.assertRaises(RuntimeError) as ctx:
            writer._send_payload(b"{}", 1)
        self.assertIn("302", str(ctx.exception))
        self.assertNotIn("event-data", str(ctx.exception))

    def test_ca_file_used_and_hostname_relaxed_only_for_loopback(self):
        with mock.patch.object(ssl.SSLContext, "load_verify_locations") as load:
            local = _writer(
                endpoint="https://localhost:8088/services/collector", ca_file="/x/ca.pem"
            )._build_ssl_context()
            remote = _writer(
                endpoint="https://hec.example.com/services/collector", ca_file="/x/ca.pem"
            )._build_ssl_context()
        load.assert_called_with(cafile="/x/ca.pem")
        self.assertEqual(local.verify_mode, ssl.CERT_REQUIRED)
        self.assertFalse(local.check_hostname)
        self.assertEqual(remote.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(remote.check_hostname)

    def test_splunk_cacert_is_default_ca(self):
        with mock.patch.object(ms, "_splunk_ca_file", return_value="/splunk/cacert.pem"), \
                mock.patch.object(ssl.SSLContext, "load_verify_locations") as load:
            writer = ms._HecBatchWriter(
                helper=_Helper(),
                endpoint="https://127.0.0.1:8088/services/collector",
                token="tok",
                verify_tls=True,
                batch_max_events=1,
                batch_max_bytes=1000,
                flush_interval_ms=1,
                retry_max_attempts=1,
                retry_backoff_ms=1,
                sourcetype="s",
                index="i",
            )
            ctx = writer._build_ssl_context()
        load.assert_called_with(cafile="/splunk/cacert.pem")
        self.assertFalse(ctx.check_hostname)


class SplunkdTlsTests(unittest.TestCase):
    def test_verified_when_splunk_ca_present(self):
        with mock.patch.object(ms, "_splunk_ca_file", return_value="/splunk/cacert.pem"), \
                mock.patch.object(ms, "_insecure_tls_allowed", return_value=False), \
                mock.patch.object(ssl.SSLContext, "load_verify_locations") as load:
            ctx = ms._splunkd_ssl_context()
        load.assert_called_with(cafile="/splunk/cacert.pem")
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)

    def test_legacy_unverified_without_ca_or_in_insecure_mode(self):
        with mock.patch.object(ms, "_splunk_ca_file", return_value=None):
            self.assertEqual(ms._splunkd_ssl_context().verify_mode, ssl.CERT_NONE)
        with mock.patch.object(ms, "_splunk_ca_file", return_value="/splunk/cacert.pem"), \
                mock.patch.object(ms, "_insecure_tls_allowed", return_value=True):
            self.assertEqual(ms._splunkd_ssl_context().verify_mode, ssl.CERT_NONE)

    def test_loopback_detection(self):
        for host in ("localhost", "127.0.0.1", "127.5.5.5", "::1", "[::1]"):
            with self.subTest(host=host):
                self.assertTrue(ms._is_loopback_host(host))
        for host in ("hec.example.com", "10.0.0.1", "", None, "localhost.evil.com"):
            with self.subTest(host=host):
                self.assertFalse(ms._is_loopback_host(host))


if __name__ == "__main__":
    unittest.main()
