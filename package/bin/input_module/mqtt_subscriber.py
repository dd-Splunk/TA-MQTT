"""
TA-MQTT  —  mqtt_subscriber input module
=========================================
UCC modular-input implementation.

Responsibilities
----------------
* validate_input()   : sanity-check the input stanza before Splunk saves it
* collect_events()   : connect to an MQTT broker and forward messages to Splunk

Authentication matrix
---------------------
| use_tls | skip_verify | ca_cert | client_cert + client_key | Result                     |
|---------|-------------|---------|--------------------------|----------------------------|
|    0    |      *      |    *    |             *            | Plain TCP (no TLS)         |
|    1    |      1      |    *    |             *            | TLS, no cert verification (requires allow_insecure_tls=1) |
|    1    |      0      |  empty  |           empty          | TLS, system CA store       |
|    1    |      0      |  set    |           empty          | TLS + custom CA            |
|    1    |      0      |  set?   |           set            | mTLS (client cert auth)    |

Anonymous access: leave username & password empty on the broker configuration.
Username/password over plain TCP (use_tls=0) is refused unless
allow_plaintext_credentials=1 is set in ta_mqtt_settings.conf [security].
"""

from __future__ import annotations

import base64
import configparser
import ipaddress
import json
import logging
import os
import queue
import re
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# paho-mqtt is installed into lib/ by ucc-gen (via lib/requirements.txt).
# The import_declare_test.py entry point adds lib/ to sys.path before this
# module is imported, so the bare import below is always safe.
# ---------------------------------------------------------------------------
import paho.mqtt.client as mqtt

logger = logging.getLogger(__name__)


# ───────────────────────────────────────────────────────────────────────────
# Helpers
# ───────────────────────────────────────────────────────────────────────────

_TRUTHY = {"1", "true", "yes", "on"}
_OUTPUT_MODES = {"modinput_single_event", "hec_batch"}
_HEC_TOKEN_REGEX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")
# Mask written by UCC in place of encrypted fields (current and legacy forms).
_ENCRYPTED_PLACEHOLDERS = {"******", "********"}
_BROKER_CONF_NAME = "ta_mqtt_mqtt_broker"
_BROKER_CREDENTIAL_REALM = (
    f"__REST_CREDENTIAL__#TA-MQTT#configs/conf-{_BROKER_CONF_NAME}"
)
_BROKER_ENCRYPTED_FIELDS = ("password", "client_key")
_LOOPBACK_HOSTNAMES = {"localhost", "localhost.localdomain"}
_HEC_RESPONSE_MAX_READ_BYTES = 64 * 1024
_HEC_ERROR_TEXT_MAX_CHARS = 100
_MAX_PAYLOAD_BYTES = 1024 * 1024
_DEFAULT_QUEUE_MAX_BYTES = 64 * 1024 * 1024
_CIM_TOPIC_SEGMENT_MAX_LEN = 64
_CIM_ACTION_SEGMENT_REGEX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_HEALTH_LOG_INTERVAL_SECS = 60.0
_QUEUE_GET_TIMEOUT_SECS = 1.0
_QUEUE_DRAIN_BATCH_SIZE = 200
_DROP_WARNING_INTERVAL_SECS = 30.0
_HEC_COLLECTION_PATH = "/servicesNS/nobody/splunk_httpinput/data/inputs/http"
_DEFAULT_QUEUE_MAXSIZE = 10_000
_RECONNECT_BACKOFF_BASE_SECS = 1.0
_RECONNECT_BACKOFF_MAX_SECS = 300.0
_RECONNECT_COOLDOWN_FAILURE_THRESHOLD = 5
_RECONNECT_COOLDOWN_SECS = 120.0


def _is_true(value: Any) -> bool:
    """Return True when a UCC checkbox / arbitrary value is logically true."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in _TRUTHY


def _read_ta_mqtt_settings_option(
    section: str,
    option: str,
    default: str = "0",
) -> str:
    """Read a TA-MQTT settings value from local/default ta_mqtt_settings.conf."""
    splunk_home = os.environ.get("SPLUNK_HOME", "/opt/splunk")
    default_path = os.path.join(
        splunk_home,
        "etc",
        "apps",
        "TA-MQTT",
        "default",
        "ta_mqtt_settings.conf",
    )
    local_path = os.path.join(
        splunk_home,
        "etc",
        "apps",
        "TA-MQTT",
        "local",
        "ta_mqtt_settings.conf",
    )
    parser = configparser.ConfigParser()
    parser.read(default_path)
    parser.read(local_path)
    if parser.has_option(section, option):
        return parser.get(section, option)
    return default


def _insecure_tls_allowed() -> bool:
    """Return True when dev/lab insecure TLS overrides are explicitly enabled."""
    return _is_true(
        _read_ta_mqtt_settings_option("security", "allow_insecure_tls", "0")
    )


def _mqtt_rc_value(rc: Any) -> int:
    """Normalize paho-mqtt v1 int / v2 ReasonCode values to an integer."""
    return int(getattr(rc, "value", rc))


def _mqtt_rc_is_success(rc: Any) -> bool:
    return _mqtt_rc_value(rc) == mqtt.MQTT_ERR_SUCCESS


def _require_insecure_tls_allowed(feature: str) -> None:
    """Reject insecure TLS options unless allow_insecure_tls is enabled."""
    if _insecure_tls_allowed():
        return
    raise ValueError(
        f"{feature} is disabled by default. Set allow_insecure_tls=1 in "
        "Configuration → Security (advanced) or ta_mqtt_settings.conf "
        "[security] for dev/lab use only."
    )


def _plaintext_credentials_allowed() -> bool:
    """Return True when MQTT credentials may be sent over a non-TLS connection."""
    return _is_true(
        _read_ta_mqtt_settings_option("security", "allow_plaintext_credentials", "0")
    )


def _check_plaintext_credentials(username: str, use_tls: bool) -> bool:
    """
    Enforce the plaintext-credential policy for an MQTT connection.

    Returns True when credentials will be sent in plaintext (allowed by
    ``allow_plaintext_credentials=1``); raises ValueError when not allowed.
    """
    if not username or use_tls:
        return False
    if _plaintext_credentials_allowed():
        return True
    raise ValueError(
        "Refusing to send MQTT username/password over a plaintext (non-TLS) "
        "connection. Enable TLS on the broker connection, or set "
        "allow_plaintext_credentials=1 in Configuration → Security (advanced) "
        "or ta_mqtt_settings.conf [security] for dev/lab use only."
    )


def _is_encrypted_placeholder(value: Any) -> bool:
    return str(value or "").strip() in _ENCRYPTED_PLACEHOLDERS


def _splunk_ca_file() -> Optional[str]:
    """Return ``$SPLUNK_HOME/etc/auth/cacert.pem`` when it exists."""
    splunk_home = os.environ.get("SPLUNK_HOME", "/opt/splunk")
    path = os.path.join(splunk_home, "etc", "auth", "cacert.pem")
    return path if os.path.isfile(path) else None


def _is_loopback_host(host: Optional[str]) -> bool:
    normalized = (host or "").strip().strip("[]").lower()
    if normalized in _LOOPBACK_HOSTNAMES:
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _verified_context_with_ca(ca_file: str, hostname: Optional[str]) -> ssl.SSLContext:
    """
    Verifying client context trusting the system store plus *ca_file*.

    Splunk's default server certificates (CN=SplunkServerDefaultCert) do not
    match loopback host names and predate Python 3.13's VERIFY_X509_STRICT
    checks, so for loopback targets the chain is still verified but the host
    name is not.
    """
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    ctx.load_verify_locations(cafile=ca_file)
    if hasattr(ssl, "VERIFY_X509_STRICT"):
        ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    if _is_loopback_host(hostname):
        ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def _splunkd_ssl_context() -> ssl.SSLContext:
    """TLS context for local splunkd management REST calls (localhost only)."""
    ca_file = _splunk_ca_file()
    if ca_file and not _insecure_tls_allowed():
        return _verified_context_with_ca(ca_file, "localhost")
    # No Splunk CA bundle available, or allow_insecure_tls=1 restores the
    # legacy behaviour for splunkd certificates signed by another CA.
    # codeql[py/request-without-certificate-validation]
    return ssl._create_unverified_context()


def _validate_hec_endpoint(raw_url: Any) -> str:
    """
    Validate the HEC endpoint URL that receives the HEC token.

    https:// is required (http:// only with allow_insecure_tls=1); embedded
    credentials, other schemes and malformed URLs are rejected.  Error
    messages never echo the URL.
    """
    url = str(raw_url or "").strip()
    if not url:
        raise ValueError("HEC Endpoint is required.")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError("HEC Endpoint must not contain whitespace or control characters.")
    try:
        parts = urllib.parse.urlsplit(url)
        _ = parts.port  # raises ValueError on an invalid port
    except ValueError:
        raise ValueError("HEC Endpoint is not a valid URL.")

    scheme = parts.scheme.lower()
    if scheme == "http":
        if not _insecure_tls_allowed():
            raise ValueError(
                "HEC Endpoint must use https://. Plain http:// requires "
                "allow_insecure_tls=1 (dev/lab only)."
            )
    elif scheme != "https":
        raise ValueError("HEC Endpoint must be an https:// URL.")

    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise ValueError("HEC Endpoint must not contain embedded credentials.")
    if not parts.hostname:
        raise ValueError("HEC Endpoint must include a host name.")
    if parts.fragment:
        raise ValueError("HEC Endpoint must not contain a URL fragment.")
    return url


def _validate_hec_ca_file(raw_path: Any) -> str:
    path = str(raw_path or "").strip()
    if not path:
        return ""
    if not os.path.isabs(path):
        raise ValueError("HEC CA Certificate File must be an absolute path.")
    if not os.path.isfile(path):
        raise ValueError("HEC CA Certificate File does not exist or is not a file.")
    return path


def _parse_positive_int(raw_value: Any, field_name: str) -> int:
    """Parse and validate positive integer settings values."""
    try:
        parsed_value = int(str(raw_value).strip())
    except (ValueError, TypeError):
        raise ValueError(f"{field_name} must be a positive integer.")
    if parsed_value < 1:
        raise ValueError(f"{field_name} must be a positive integer.")
    return parsed_value


def _decode_payload(payload_bytes: Any) -> Dict[str, Any]:
    """Decode MQTT payload with explicit fallback metadata for non-UTF bytes."""
    if payload_bytes in (None, b""):
        return {
            "payload": "",
            "payload_encoding": "utf-8",
            "payload_decode_fallback": False,
        }

    if isinstance(payload_bytes, str):
        return {
            "payload": payload_bytes,
            "payload_encoding": "utf-8",
            "payload_decode_fallback": False,
        }

    try:
        payload_text = payload_bytes.decode("utf-8")
        return {
            "payload": payload_text,
            "payload_encoding": "utf-8",
            "payload_decode_fallback": False,
        }
    except (UnicodeDecodeError, AttributeError):
        fallback_text = payload_bytes.decode("utf-8", errors="replace")
        payload_b64 = base64.b64encode(payload_bytes).decode("ascii")
        return {
            "payload": fallback_text,
            "payload_encoding": "utf-8-replace",
            "payload_decode_fallback": True,
            "payload_base64": payload_b64,
        }


def _parse_json_object(payload_text: str) -> Dict[str, Any] | None:
    """Return a dict when payload_text is a JSON object; otherwise None."""
    if not isinstance(payload_text, str):
        return None

    stripped = payload_text.strip()
    if not stripped.startswith("{") or not stripped.endswith("}"):
        return None

    try:
        parsed = json.loads(stripped)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None

    return parsed if isinstance(parsed, dict) else None


def _enrich_envelope_cim(fields: Dict[str, Any]) -> Dict[str, Any]:
    """Add CIM-oriented envelope fields for IoT / Network Traffic models."""
    topic = str(fields.get("topic", "") or "")
    parts = topic.split("/")

    # Topic segments are publisher-controlled; only well-formed short ASCII
    # values are promoted to indexed CIM fields.
    if (
        len(parts) >= 4
        and parts[2].isascii()
        and parts[2].isalnum()
        and len(parts[2]) <= _CIM_TOPIC_SEGMENT_MAX_LEN
    ):
        fields["dvc"] = parts[2]
        fields["src"] = parts[2]

    if len(parts) >= 4 and _CIM_ACTION_SEGMENT_REGEX.fullmatch(parts[3]):
        fields["mqtt_message_type"] = parts[3]
        fields["action"] = parts[3]

    broker = fields.get("broker")
    if broker:
        fields["app"] = broker

    fields["transport"] = "mqtt"
    return fields


def _estimate_event_bytes(event_dict: Dict[str, Any]) -> int:
    """Approximate in-memory size of a queued event (string payload fields + topic)."""
    total = 0
    for value in event_dict.values():
        if isinstance(value, str):
            total += len(value)
    return total


def _hec_event_parts(event_dict: Dict[str, Any]) -> tuple[Any, Dict[str, Any] | None]:
    """
    Split an MQTT event for Splunk HEC.

    JSON MQTT bodies are sent as the HEC ``event`` so ``KV_MODE=json`` can extract
    their keys from ``_raw``. Envelope metadata is sent via HEC ``fields``.
    """
    payload_text = event_dict.get("payload", "")
    parsed_body = _parse_json_object(payload_text)
    if parsed_body is None:
        return event_dict, None

    envelope = _enrich_envelope_cim(dict(event_dict))
    if parsed_body is not None:
        # Keep audit copy but avoid indexing the same JSON twice (event body + payload field).
        payload_text = envelope.pop("payload", "")
        if payload_text:
            envelope["mqtt_payload"] = payload_text
    return parsed_body, envelope


def _get_broker_config(helper, broker_name: str) -> Dict[str, str]:
    """
    Retrieve a broker stanza from ``ta_mqtt_mqtt_broker.conf`` with its
    encrypted fields (password, client_key) decrypted from Splunk credential
    storage (UCC realm ``__REST_CREDENTIAL__#TA-MQTT#configs/conf-<conf>``).
    The session key is provided by the UCC helper context.
    """
    try:
        from solnlib import conf_manager  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "solnlib is not available.  "
            "Run 'ucc-gen build' to install dependencies."
        ) from exc

    mgmt_port = int(os.environ.get("SPLUNK_MGMT_PORT", "8089"))
    session_key = helper.context_meta.get("session_key", "")
    if not session_key:
        raise RuntimeError("Splunk session key is not available.")

    manager = conf_manager.ConfManager(
        session_key,
        "TA-MQTT",
        owner="nobody",
        scheme="https",
        host="localhost",
        port=mgmt_port,
        realm=_BROKER_CREDENTIAL_REALM,
    )
    try:
        stanza = manager.get_conf(_BROKER_CONF_NAME).get(broker_name)
    except (
        conf_manager.ConfStanzaNotExistException,
        conf_manager.ConfManagerException,
    ):
        raise ValueError(
            f"Broker '{broker_name}' not found in {_BROKER_CONF_NAME}.conf.  "
            "Please create it on the Configuration → MQTT Brokers page."
        )
    except (conf_manager.CredentialNotExistException, KeyError, ValueError) as exc:
        # The conf holds the '******' mask but the credential entry is missing
        # or unreadable; never authenticate with the mask itself.
        raise RuntimeError(
            f"Encrypted credentials for broker '{broker_name}' could not be "
            "read from Splunk credential storage. Re-enter the password / "
            "client private key on the broker configuration page."
        ) from exc

    content = {
        k: v
        for k, v in dict(stanza).items()
        if not str(k).startswith("eai:")
    }
    for field_name in _BROKER_ENCRYPTED_FIELDS:
        if _is_encrypted_placeholder(content.get(field_name)):
            raise RuntimeError(
                f"Broker '{broker_name}' field '{field_name}' is still masked "
                "after decryption. Re-enter it on the broker configuration page."
            )
    return content


def _splunk_rest_json(helper, method: str, path: str, payload=None) -> Dict[str, Any]:
    mgmt_port = int(os.environ.get("SPLUNK_MGMT_PORT", "8089"))
    session_key = helper.context_meta.get("session_key", "")
    if not session_key:
        raise RuntimeError("Splunk session key is not available.")

    url = f"https://localhost:{mgmt_port}{path}"
    body = None
    if payload is not None:
        body = urllib.parse.urlencode(payload).encode("utf-8")

    request = urllib.request.Request(
        url,
        data=body,
        headers={"Authorization": f"Splunk {session_key}"},
        method=method,
    )
    with urllib.request.urlopen(
        request,
        timeout=10,
        context=_splunkd_ssl_context(),
    ) as response:
        response_body = response.read().decode("utf-8", errors="replace")
    if not response_body:
        return {}
    return json.loads(response_body)


def _hec_token_name(stanza_name: str) -> str:
    return f"ta_mqtt_{stanza_name}"


def _get_input_stanza_name(helper) -> str:
    raw_stanza_names = helper.get_input_stanza_names()
    if isinstance(raw_stanza_names, str):
        return raw_stanza_names
    try:
        return next(iter(raw_stanza_names))
    except Exception:
        return "splunk"


def _lookup_hec_token(helper, stanza_name: str) -> str:
    response = _splunk_rest_json(
        helper,
        "GET",
        f"{_HEC_COLLECTION_PATH}?output_mode=json&count=0",
    )
    wanted_name = f"http://{_hec_token_name(stanza_name)}"
    for entry in response.get("entry", []):
        if entry.get("name") == wanted_name:
            return entry.get("content", {}).get("token", "")
    return ""


def _create_hec_token(helper, stanza_name: str, index: str, sourcetype: str) -> str:
    request_payload = {
        "name": _hec_token_name(stanza_name),
        "index": index,
        "indexes": index,
    }
    if sourcetype:
        request_payload["sourcetype"] = sourcetype

    response = _splunk_rest_json(
        helper,
        "POST",
        f"{_HEC_COLLECTION_PATH}?output_mode=json",
        payload=request_payload,
    )
    return response.get("entry", [{}])[0].get("content", {}).get("token", "")


def _ensure_runtime_hec_token(
    helper,
    stanza_name: str,
    index: str,
    sourcetype: str,
    current_token: str,
) -> str:
    actual_token = _lookup_hec_token(helper, stanza_name)
    if not actual_token:
        actual_token = _create_hec_token(helper, stanza_name, index, sourcetype)
        if not actual_token:
            raise RuntimeError(
                f"Failed to provision a Splunk HEC token for input '{stanza_name}'."
            )
        helper.log_info(f"Provisioned Splunk HEC token for input '{stanza_name}'.")

    # The token is not written back to inputs.conf: the stored copy is
    # encrypted by the UCC REST handler on create/edit, and the live token
    # from splunk_httpinput is authoritative at runtime.
    if current_token != actual_token and not _is_encrypted_placeholder(current_token):
        helper.log_info(
            f"Stored HEC token for input '{stanza_name}' differs from the active "
            "Splunk HEC token; using the active token. Re-save the input to "
            "refresh the stored (encrypted) copy."
        )

    return actual_token


class _TLSSetup:
    """
    Encapsulates TLS / mTLS configuration and certificate temp-file lifecycle.

    Usage::

        with _TLSSetup(broker_config) as tls:
            if tls.enabled:
                client.tls_set_context(tls.context)
    """

    def __init__(self, broker_config: Dict[str, str]) -> None:
        self.enabled: bool = _is_true(broker_config.get("use_tls", "0"))
        self.context: Optional[ssl.SSLContext] = None
        self._tmp_files: List[str] = []
        self._broker_config = broker_config

    def __enter__(self) -> "_TLSSetup":
        if self.enabled:
            self.context = self._build_context()
        return self

    def __exit__(self, *_) -> None:
        for path in list(self._tmp_files):
            self._remove_tmp(path)

    def _remove_tmp(self, path: Optional[str]) -> None:
        if not path:
            return
        try:
            os.unlink(path)
        except OSError:
            pass
        if path in self._tmp_files:
            self._tmp_files.remove(path)

    # ------------------------------------------------------------------
    def _write_tmp(self, content: str, suffix: str = ".pem") -> str:
        """Write *content* to a secure temp file and return its path."""
        fd, path = tempfile.mkstemp(suffix=suffix, prefix="ta_mqtt_")
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(content)
            os.chmod(path, 0o600)
        except Exception:
            os.unlink(path)
            raise
        self._tmp_files.append(path)
        return path

    def _build_context(self) -> ssl.SSLContext:
        cfg = self._broker_config
        skip_verify = _is_true(cfg.get("skip_verify", "0"))
        ca_cert_pem = (cfg.get("ca_cert", "") or "").strip()
        client_cert = (cfg.get("client_cert", "") or "").strip()
        client_key = (cfg.get("client_key", "") or "").strip()

        # ── Build the SSLContext ───────────────────────────────────────────
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

        if skip_verify:
            _require_insecure_tls_allowed("MQTT broker skip_verify")
            # Dev/lab only — requires allow_insecure_tls=1 in ta_mqtt_settings.
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            logger.warning(
                "TLS certificate verification is DISABLED for this broker.  "
                "This is insecure in production environments."
            )
        else:
            ctx.check_hostname = True
            ctx.verify_mode = ssl.CERT_REQUIRED
            if ca_cert_pem:
                # Custom CA certificate (PEM string loaded in-memory)
                ctx.load_verify_locations(cadata=ca_cert_pem)
                logger.debug("Loaded custom CA certificate from configuration.")
            else:
                # Fall back to the platform / system trust store
                ctx.load_default_certs(ssl.Purpose.SERVER_AUTH)
                logger.debug("Using system CA trust store.")

        # ── Optional client cert + key (mTLS) ─────────────────────────────
        if client_cert and client_key:
            if _is_encrypted_placeholder(client_key):
                raise ValueError(
                    "Client Private Key is masked ('******'); the decrypted "
                    "key could not be read from Splunk credential storage."
                )
            cert_path: Optional[str] = None
            key_path: Optional[str] = None
            try:
                cert_path = self._write_tmp(client_cert, suffix=".cert.pem")
                key_path = self._write_tmp(client_key, suffix=".key.pem")
                ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
            finally:
                # The SSLContext keeps the loaded key; no need to leave it on disk.
                self._remove_tmp(key_path)
                self._remove_tmp(cert_path)
            logger.debug("Loaded client certificate and private key for mTLS.")
        elif client_cert or client_key:
            raise ValueError(
                "Both 'Client Certificate' and 'Client Private Key' must be "
                "provided together for mTLS.  Only one of them is set."
            )

        return ctx


class _EgressWriter:
    """Abstract egress writer interface for output strategy selection."""

    def write(self, event_dict: Dict[str, Any], host: str, port: int) -> None:
        raise NotImplementedError

    def flush(self, force: bool = False) -> None:
        del force

    def close(self) -> None:
        self.flush(force=True)


class _ModInputSingleEventWriter(_EgressWriter):
    """Current behavior: write each event individually via ew.write_event."""

    def __init__(self, helper, ew, sourcetype: str, index: str) -> None:
        self._helper = helper
        self._ew = ew
        self._sourcetype = sourcetype
        self._index = index

    def write(self, event_dict: Dict[str, Any], host: str, port: int) -> None:
        splunk_event = self._helper.new_event(
            data=json.dumps(event_dict, ensure_ascii=False),
            time=None,  # let Splunk assign _time = now
            host=host,
            source=f"mqtt://{host}:{port}/{event_dict['topic']}",
            sourcetype=self._sourcetype,
            index=self._index,
            done=True,
            unbroken=True,
        )
        self._ew.write_event(splunk_event)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so the HEC token is never re-sent to another URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _HecBatchWriter(_EgressWriter):
    """Batch egress writer that sends newline-delimited events to Splunk HEC."""

    def __init__(
        self,
        helper,
        endpoint: str,
        token: str,
        verify_tls: bool,
        batch_max_events: int,
        batch_max_bytes: int,
        flush_interval_ms: int,
        retry_max_attempts: int,
        retry_backoff_ms: int,
        sourcetype: str,
        index: str,
        ca_file: str = "",
    ) -> None:
        self._helper = helper
        self._endpoint = endpoint
        self._token = token
        self._verify_tls = verify_tls
        self._ca_file = ca_file
        self._batch_max_events = batch_max_events
        self._batch_max_bytes = batch_max_bytes
        self._flush_interval_ms = flush_interval_ms
        self._retry_max_attempts = retry_max_attempts
        self._retry_backoff_ms = retry_backoff_ms
        self._sourcetype = sourcetype
        self._index = index

        self._buffer_lines: List[str] = []
        self._buffer_bytes = 0
        self._last_flush_monotonic = time.monotonic()

        self._hec_batches_sent = 0
        self._hec_batches_failed = 0
        self._hec_events_sent = 0
        self._hec_events_failed = 0
        self._hec_retries = 0
        self._closed = False
        self._close_calls = 0
        self._opener = urllib.request.build_opener(
            _NoRedirectHandler(),
            urllib.request.HTTPSHandler(context=self._build_ssl_context()),
        )

    def _build_hec_payload_line(
        self,
        event_dict: Dict[str, Any],
        host: str,
        port: int,
    ) -> str:
        topic = event_dict.get("topic", "")
        event_body, envelope_fields = _hec_event_parts(event_dict)
        hec_event: Dict[str, Any] = {
            "event": event_body,
            "host": host,
            "source": f"mqtt://{host}:{port}/{topic}",
            "sourcetype": self._sourcetype,
            "index": self._index,
        }
        if envelope_fields:
            hec_event["fields"] = envelope_fields
        return json.dumps(hec_event, ensure_ascii=False, separators=(",", ":"))

    def write(self, event_dict: Dict[str, Any], host: str, port: int) -> None:
        line = self._build_hec_payload_line(event_dict=event_dict, host=host, port=port)
        line_bytes = len(line.encode("utf-8")) + 1

        if (
            self._buffer_lines
            and self._buffer_bytes + line_bytes > self._batch_max_bytes
        ):
            self.flush(force=True)

        self._buffer_lines.append(line)
        self._buffer_bytes += line_bytes

        if (
            len(self._buffer_lines) >= self._batch_max_events
            or self._buffer_bytes >= self._batch_max_bytes
        ):
            self.flush(force=True)

    def _build_ssl_context(self):
        if not self._endpoint.lower().startswith("https://"):
            return None
        if self._verify_tls:
            ca_file = self._ca_file or _splunk_ca_file()
            if ca_file:
                hostname = urllib.parse.urlsplit(self._endpoint).hostname
                return _verified_context_with_ca(ca_file, hostname)
            return ssl.create_default_context()
        # Gated by allow_insecure_tls at collect_events(); intentional when allowed.
        # codeql[py/request-without-certificate-validation]
        return ssl._create_unverified_context()

    def _send_payload(self, payload: bytes, events_in_batch: int) -> None:
        headers = {
            "Authorization": f"Splunk {self._token}",
            "Content-Type": "application/json",
        }
        request = urllib.request.Request(
            self._endpoint,
            data=payload,
            headers=headers,
            method="POST",
        )

        last_error: Optional[Exception] = None
        for attempt_index in range(self._retry_max_attempts):
            try:
                try:
                    with self._opener.open(request, timeout=10) as response:
                        status_code = response.getcode()
                        response_body = response.read(
                            _HEC_RESPONSE_MAX_READ_BYTES
                        ).decode("utf-8", errors="replace")
                except urllib.error.HTTPError as http_error:
                    # Covers refused redirects (3xx) and 4xx/5xx; the body is
                    # not logged because it may echo submitted data.
                    http_error.close()
                    raise RuntimeError(f"HEC HTTP status={http_error.code}") from None

                if status_code != 200:
                    raise RuntimeError(f"HEC HTTP status={status_code}")

                try:
                    parsed_response = json.loads(response_body)
                except ValueError:
                    raise RuntimeError("HEC returned a non-JSON response") from None
                if int(parsed_response.get("code", 1)) != 0:
                    error_text = str(parsed_response.get("text", ""))
                    raise RuntimeError(
                        "HEC application error "
                        f"code={parsed_response.get('code')} "
                        f"text={error_text[:_HEC_ERROR_TEXT_MAX_CHARS]!r}"
                    )

                self._hec_batches_sent += 1
                self._hec_events_sent += events_in_batch
                return
            except Exception as exc:
                last_error = exc
                if attempt_index + 1 < self._retry_max_attempts:
                    self._hec_retries += 1
                    backoff_seconds = (
                        self._retry_backoff_ms * (2**attempt_index)
                    ) / 1000.0
                    time.sleep(backoff_seconds)

        self._hec_batches_failed += 1
        self._hec_events_failed += events_in_batch
        raise RuntimeError(f"HEC batch send failed after retries: {last_error}")

    def flush(self, force: bool = False) -> bool:
        """Flush the buffer if conditions are met.  Returns True if a flush was performed."""
        if not self._buffer_lines:
            return False

        if not force:
            elapsed_ms = (time.monotonic() - self._last_flush_monotonic) * 1000.0
            if (
                len(self._buffer_lines) < self._batch_max_events
                and self._buffer_bytes < self._batch_max_bytes
                and elapsed_ms < self._flush_interval_ms
            ):
                return False

        lines = self._buffer_lines
        buffered_bytes = self._buffer_bytes
        self._buffer_lines = []
        self._buffer_bytes = 0
        self._last_flush_monotonic = time.monotonic()

        payload = ("\n".join(lines) + "\n").encode("utf-8")
        events_in_batch = len(lines)

        try:
            self._send_payload(payload=payload, events_in_batch=events_in_batch)
            self._helper.log_debug(
                "HEC batch sent "
                f"events={events_in_batch} bytes={buffered_bytes} "
                f"retries_total={self._hec_retries}"
            )
        except Exception as exc:
            self._helper.log_error(
                "HEC batch flush failed; dropping buffered events "
                f"events={events_in_batch} error={exc}"
            )
        return True

    def close(self) -> None:
        self._close_calls += 1
        if self._closed:
            self._helper.log_debug(
                "HEC batch writer close called after writer already closed; "
                f"close_calls={self._close_calls}"
            )
            return

        buffered_events_before_close = len(self._buffer_lines)
        buffered_bytes_before_close = self._buffer_bytes
        flushed_on_close = False

        try:
            flushed_on_close = self.flush(force=True)
        finally:
            self._closed = True
            self._helper.log_info(
                "HEC batch writer summary "
                f"close_calls={self._close_calls} "
                f"flushed_on_close={1 if flushed_on_close else 0} "
                f"buffered_events_before_close={buffered_events_before_close} "
                f"buffered_bytes_before_close={buffered_bytes_before_close} "
                f"buffered_events_after_close={len(self._buffer_lines)} "
                f"buffered_bytes_after_close={self._buffer_bytes} "
                f"batches_sent={self._hec_batches_sent} "
                f"batches_failed={self._hec_batches_failed} "
                f"events_sent={self._hec_events_sent} "
                f"events_failed={self._hec_events_failed} "
                f"retries={self._hec_retries}"
            )


def _build_egress_writer(
    helper,
    ew,
    output_mode: str,
    sourcetype: str,
    index: str,
    hec_endpoint: str,
    hec_token: str,
    hec_verify_tls: bool,
    hec_batch_max_events: int,
    hec_batch_max_bytes: int,
    hec_flush_interval_ms: int,
    hec_retry_max_attempts: int,
    hec_retry_backoff_ms: int,
    hec_ca_file: str = "",
):
    """Return the active egress writer.

    `modinput_single_event` preserves current behavior.
    `hec_batch` enables batch POSTs to HEC.
    """
    normalized_mode = (output_mode or "modinput_single_event").strip().lower()
    if normalized_mode == "hec_batch":
        return _HecBatchWriter(
            helper=helper,
            endpoint=hec_endpoint,
            token=hec_token,
            verify_tls=hec_verify_tls,
            batch_max_events=hec_batch_max_events,
            batch_max_bytes=hec_batch_max_bytes,
            flush_interval_ms=hec_flush_interval_ms,
            retry_max_attempts=hec_retry_max_attempts,
            retry_backoff_ms=hec_retry_backoff_ms,
            sourcetype=sourcetype,
            index=index,
            ca_file=hec_ca_file,
        )
    return _ModInputSingleEventWriter(helper, ew, sourcetype, index)


# ───────────────────────────────────────────────────────────────────────────
# UCC entry points
# ───────────────────────────────────────────────────────────────────────────


def validate_input(helper, definition) -> None:
    """
    Called by Splunk when the user saves or edits an input stanza.

    Raises ValueError to surface a message in the UCC UI.
    """
    params = definition.parameters

    broker_name = params.get("broker", "").strip()
    if not broker_name:
        raise ValueError("An MQTT Broker must be selected.")

    topic = params.get("topic", "").strip()
    if not topic:
        raise ValueError("Topic Filter cannot be empty.")

    qos_raw = params.get("qos", "0")
    try:
        qos = int(qos_raw)
        if qos not in (0, 1, 2):
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError("QoS must be 0, 1, or 2.")

    interval_raw = params.get("interval", "30")
    try:
        interval = int(interval_raw)
        if interval < 1:
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError("Reconnect Interval must be a positive integer.")

    batch_mode = _is_true(params.get("batch_mode", "1"))
    output_mode = "hec_batch" if batch_mode else "modinput_single_event"

    if output_mode == "hec_batch":
        hec_endpoint = str(params.get("hec_endpoint", "")).strip()
        if not hec_endpoint:
            raise ValueError(
                "HEC Endpoint is required when Batch Output Mode is enabled."
            )
        _validate_hec_endpoint(hec_endpoint)

        hec_token = str(params.get("hec_token", "")).strip()
        if (
            hec_token
            and not _is_encrypted_placeholder(hec_token)
            and not _HEC_TOKEN_REGEX.fullmatch(hec_token)
        ):
            raise ValueError(
                "HEC Token must be 1-64 chars and contain only letters, "
                "digits, or '-'."
            )

    _validate_hec_ca_file(params.get("hec_ca_file", ""))

    _parse_positive_int(
        params.get("hec_batch_max_events", "500"),
        "HEC Batch Max Events",
    )
    _parse_positive_int(
        params.get("hec_batch_max_bytes", "1048576"),
        "HEC Batch Max Bytes",
    )
    _parse_positive_int(
        params.get("hec_flush_interval_ms", "250"),
        "HEC Flush Interval",
    )
    _parse_positive_int(
        params.get("hec_retry_max_attempts", "5"),
        "HEC Retry Max Attempts",
    )
    _parse_positive_int(
        params.get("hec_retry_backoff_ms", "200"),
        "HEC Retry Backoff",
    )
    _parse_positive_int(
        params.get("queue_maxsize", str(_DEFAULT_QUEUE_MAXSIZE)),
        "Event Queue Max Size",
    )

    if not _is_true(params.get("hec_verify_tls", "1")):
        _require_insecure_tls_allowed("HEC TLS verification disabled")


def collect_events(helper, ew) -> None:
    """
    Main data collection loop.

    * Fetches broker config from Splunk REST.
    * Establishes an MQTT connection (plain, TLS, or mTLS).
    * Subscribes to the configured topic filter.
    * Writes received messages as JSON events to Splunk indefinitely.
    * Reconnects automatically on disconnection.
    """

    # ── Input parameters ──────────────────────────────────────────────────
    broker_name = helper.get_arg("broker") or ""
    topic = (helper.get_arg("topic") or "").strip()
    if not topic:
        helper.log_error(
            "Topic Filter is empty; refusing to subscribe. Set an explicit "
            "topic filter on the input (use '#' only if you intend to "
            "capture every topic)."
        )
        return
    qos = int(helper.get_arg("qos") or 0)
    sourcetype = helper.get_arg("sourcetype") or "mqtt:message"
    index = helper.get_arg("index") or "default"
    batch_mode_enabled = _is_true(helper.get_arg("batch_mode") or "1")
    output_mode = "hec_batch" if batch_mode_enabled else "modinput_single_event"

    hec_endpoint = (
        helper.get_arg("hec_endpoint")
        or "https://localhost:8088/services/collector/event"
    ).strip()
    hec_token = (helper.get_arg("hec_token") or "").strip()
    hec_verify_tls = _is_true(helper.get_arg("hec_verify_tls") or "1")
    if not hec_verify_tls:
        _require_insecure_tls_allowed("HEC TLS verification disabled")
    hec_batch_max_events = _parse_positive_int(
        helper.get_arg("hec_batch_max_events") or "500",
        "HEC Batch Max Events",
    )
    hec_batch_max_bytes = _parse_positive_int(
        helper.get_arg("hec_batch_max_bytes") or "1048576",
        "HEC Batch Max Bytes",
    )
    hec_flush_interval_ms = _parse_positive_int(
        helper.get_arg("hec_flush_interval_ms") or "250",
        "HEC Flush Interval",
    )
    hec_retry_max_attempts = _parse_positive_int(
        helper.get_arg("hec_retry_max_attempts") or "5",
        "HEC Retry Max Attempts",
    )
    hec_retry_backoff_ms = _parse_positive_int(
        helper.get_arg("hec_retry_backoff_ms") or "200",
        "HEC Retry Backoff",
    )
    queue_maxsize = _parse_positive_int(
        helper.get_arg("queue_maxsize") or str(_DEFAULT_QUEUE_MAXSIZE),
        "Event Queue Max Size",
    )

    client_id = helper.get_arg("mqtt_client_id") or ""
    if str(client_id).strip().lower() == "auto":
        client_id = ""
    interval = int(helper.get_arg("interval") or 30)
    stanza_name = _get_input_stanza_name(helper)

    # Derive a unique, deterministic client ID from the input stanza name
    # when the user has not specified one explicitly.
    if not client_id:
        client_id = f"splunk-ta-mqtt-{stanza_name}"

    if _insecure_tls_allowed():
        helper.log_warning(
            "allow_insecure_tls=1 is active (Configuration → Security). "
            "MQTT skip_verify, disabled HEC TLS verification, http:// HEC "
            "endpoints and unverified local splunkd calls are permitted. "
            "Do not use this setting in production."
        )

    try:
        hec_ca_file = _validate_hec_ca_file(helper.get_arg("hec_ca_file") or "")
    except ValueError as exc:
        helper.log_error(f"Invalid HEC CA certificate file: {exc}")
        return

    if output_mode == "hec_batch":
        if not hec_endpoint:
            helper.log_error("output_mode='hec_batch' requires hec_endpoint.")
            return
        try:
            hec_endpoint = _validate_hec_endpoint(hec_endpoint)
        except ValueError as exc:
            helper.log_error(f"Invalid HEC endpoint: {exc}")
            return
        if hec_endpoint.lower().startswith("http://"):
            helper.log_warning(
                "HEC endpoint uses plain http://; the HEC token and events are "
                "sent unencrypted (permitted by allow_insecure_tls=1)."
            )
        try:
            hec_token = _ensure_runtime_hec_token(
                helper=helper,
                stanza_name=stanza_name,
                index=index,
                sourcetype=sourcetype,
                current_token=hec_token,
            )
        except Exception as exc:
            helper.log_error(f"Unable to provision a valid HEC token: {exc}")
            return

    helper.log_info(
        f"Starting MQTT input  broker={broker_name!r}  topic={topic!r}  "
        f"qos={qos}  client_id={client_id!r}  batch_mode={'1' if batch_mode_enabled else '0'} "
        f"queue_maxsize={queue_maxsize} max_payload_bytes={_MAX_PAYLOAD_BYTES}"
    )

    # ── Broker configuration ──────────────────────────────────────────────
    try:
        broker_cfg = _get_broker_config(helper, broker_name)
    except Exception as exc:
        helper.log_error(f"Cannot load broker configuration: {exc}")
        return

    host = broker_cfg.get("host", "localhost").strip()
    port = int(broker_cfg.get("port", "1883"))
    username = (broker_cfg.get("username", "") or "").strip()
    password = (broker_cfg.get("password", "") or "").strip()

    try:
        plaintext_credentials = _check_plaintext_credentials(
            username, _is_true(broker_cfg.get("use_tls", "0"))
        )
    except ValueError as exc:
        helper.log_error(f"Broker '{broker_name}' ({host}:{port}): {exc}")
        return
    if plaintext_credentials:
        helper.log_warning(
            f"Broker '{broker_name}' ({host}:{port}): MQTT username/password "
            "are sent in PLAINTEXT because TLS is disabled "
            "(permitted by allow_plaintext_credentials=1). Enable TLS for "
            "production use."
        )

    # ── Thread-safe event queue ───────────────────────────────────────────
    # MQTT callbacks run in paho's network thread; Splunk's ew.write_event()
    # should only be called from the main thread → use a queue.  The queue
    # is bounded by item count and (via queued_bytes) by approximate size.
    event_q: "queue.Queue[Tuple[float, Dict[str, Any], int]]" = queue.Queue(
        maxsize=queue_maxsize
    )
    queue_max_bytes = _DEFAULT_QUEUE_MAX_BYTES

    shutdown_evt = threading.Event()
    stats_lock = threading.Lock()
    runtime_stats: Dict[str, Any] = {
        "messages_received": 0,
        "messages_written": 0,
        "messages_dropped": 0,
        "reconnect_attempts": 0,
        "reconnect_consecutive_failures": 0,
        "reconnect_cooldowns": 0,
        "reconnect_backoff_s": float(interval),
        "queue_high_water": 0,
        "last_write_monotonic": None,
        "last_health_log": time.monotonic(),
        "last_logged_received": 0,
        "last_logged_written": 0,
        "last_logged_dropped": 0,
        "last_logged_reconnects": 0,
        "lag_window_count": 0,
        "lag_window_sum": 0.0,
        "lag_window_max": 0.0,
        "last_drop_warning": 0.0,
        "suppressed_drop_warnings": 0,
        "last_dropped_topic": None,
        "queued_bytes": 0,
    }

    def _safe_qsize() -> int:
        try:
            return event_q.qsize()
        except NotImplementedError:
            return -1

    def _update_queue_high_water(queue_depth: int) -> None:
        if queue_depth < 0:
            return
        with stats_lock:
            runtime_stats["queue_high_water"] = max(
                runtime_stats["queue_high_water"], queue_depth
            )

    def _record_write(lag_seconds: float) -> None:
        now_monotonic = time.monotonic()
        with stats_lock:
            runtime_stats["messages_written"] += 1
            runtime_stats["lag_window_count"] += 1
            runtime_stats["lag_window_sum"] += lag_seconds
            runtime_stats["lag_window_max"] = max(
                runtime_stats["lag_window_max"], lag_seconds
            )
            runtime_stats["last_write_monotonic"] = now_monotonic

    def _record_reconnect_attempt() -> None:
        with stats_lock:
            runtime_stats["reconnect_attempts"] += 1

    def _log_drop_warning(topic_name: str, reason: str = "Event queue is full") -> None:
        topic_name = str(topic_name)[:200]
        now_monotonic = time.monotonic()
        with stats_lock:
            runtime_stats["messages_dropped"] += 1
            runtime_stats["last_dropped_topic"] = topic_name
            should_log = (
                now_monotonic - runtime_stats["last_drop_warning"]
                >= _DROP_WARNING_INTERVAL_SECS
            )
            suppressed = runtime_stats["suppressed_drop_warnings"]
            if should_log:
                runtime_stats["last_drop_warning"] = now_monotonic
                runtime_stats["suppressed_drop_warnings"] = 0
                queue_high_water = runtime_stats["queue_high_water"]
            else:
                runtime_stats["suppressed_drop_warnings"] += 1
                queue_high_water = None
                suppressed = None
        if should_log:
            suppressed_suffix = f" suppressed={suppressed}" if suppressed else ""
            helper.log_warning(
                f"{reason}; dropping MQTT message on "
                f"topic={topic_name!r}.{suppressed_suffix} "
                f"queue_high_water={queue_high_water}. Consider increasing "
                "throughput or reducing topic breadth."
            )

    def _maybe_log_health(force: bool = False) -> None:
        now_monotonic = time.monotonic()
        queue_depth = _safe_qsize()
        if queue_depth >= 0:
            _update_queue_high_water(queue_depth)

        with stats_lock:
            if (
                not force
                and now_monotonic - runtime_stats["last_health_log"]
                < _HEALTH_LOG_INTERVAL_SECS
            ):
                return

            received_delta = (
                runtime_stats["messages_received"]
                - runtime_stats["last_logged_received"]
            )
            written_delta = (
                runtime_stats["messages_written"] - runtime_stats["last_logged_written"]
            )
            dropped_delta = (
                runtime_stats["messages_dropped"] - runtime_stats["last_logged_dropped"]
            )
            reconnect_delta = (
                runtime_stats["reconnect_attempts"]
                - runtime_stats["last_logged_reconnects"]
            )

            lag_count = runtime_stats["lag_window_count"]
            lag_avg_ms = (
                (runtime_stats["lag_window_sum"] / lag_count) * 1000.0
                if lag_count
                else 0.0
            )
            lag_max_ms = runtime_stats["lag_window_max"] * 1000.0
            last_write_monotonic = runtime_stats["last_write_monotonic"]
            queue_high_water = runtime_stats["queue_high_water"]
            last_dropped_topic = runtime_stats["last_dropped_topic"]
            reconnect_consecutive_failures = runtime_stats[
                "reconnect_consecutive_failures"
            ]
            reconnect_cooldowns = runtime_stats["reconnect_cooldowns"]
            reconnect_backoff_s = runtime_stats["reconnect_backoff_s"]
            queued_bytes = runtime_stats["queued_bytes"]

            runtime_stats["last_health_log"] = now_monotonic
            runtime_stats["last_logged_received"] = runtime_stats["messages_received"]
            runtime_stats["last_logged_written"] = runtime_stats["messages_written"]
            runtime_stats["last_logged_dropped"] = runtime_stats["messages_dropped"]
            runtime_stats["last_logged_reconnects"] = runtime_stats[
                "reconnect_attempts"
            ]
            runtime_stats["lag_window_count"] = 0
            runtime_stats["lag_window_sum"] = 0.0
            runtime_stats["lag_window_max"] = 0.0

        idle_seconds = (
            now_monotonic - last_write_monotonic
            if last_write_monotonic is not None
            else None
        )
        idle_fragment = (
            f" idle_for_s={idle_seconds:.2f}" if idle_seconds is not None else ""
        )
        drop_fragment = (
            f" last_dropped_topic={last_dropped_topic!r}"
            if last_dropped_topic is not None
            else ""
        )
        helper.log_info(
            "MQTT runtime summary "
            f"broker={broker_name!r} recv_delta={received_delta} "
            f"written_delta={written_delta} dropped_delta={dropped_delta} "
            f"reconnect_delta={reconnect_delta} queue_depth={queue_depth} "
            f"queue_capacity={queue_maxsize} "
            f"queue_bytes={queued_bytes} queue_max_bytes={queue_max_bytes} "
            f"reconnect_consecutive_failures={reconnect_consecutive_failures} "
            f"reconnect_backoff_s={reconnect_backoff_s:.1f} "
            f"reconnect_cooldowns={reconnect_cooldowns} "
            f"queue_high_water={queue_high_water} lag_avg_ms={lag_avg_ms:.2f} "
            f"lag_max_ms={lag_max_ms:.2f}{idle_fragment}{drop_fragment}"
        )

    # ── MQTT callbacks (paho-mqtt 2.x CallbackAPIVersion.VERSION2) ───────
    def on_connect(client, userdata, flags, reason_code, properties):
        del userdata, flags, properties
        if _mqtt_rc_is_success(reason_code):
            helper.log_info(
                f"Connected to {host}:{port} as {client_id!r}.  "
                f"Subscribing to '{topic}' QoS {qos}."
            )
            result, mid = client.subscribe(topic, qos=qos)
            if not _mqtt_rc_is_success(result):
                helper.log_error(
                    f"Subscribe call failed: rc={_mqtt_rc_value(result)}"
                )
        else:
            rc = _mqtt_rc_value(reason_code)
            reason = {
                1: "Unacceptable protocol version",
                2: "Identifier rejected",
                3: "Server unavailable",
                4: "Bad username or password",
                5: "Not authorised",
            }.get(rc, f"Unknown rc={rc}")
            helper.log_error(f"MQTT connection refused: {reason}")

    def on_disconnect(client, userdata, disconnect_flags, reason_code, properties):
        del client, userdata, disconnect_flags, properties
        if _mqtt_rc_is_success(reason_code):
            helper.log_info("MQTT disconnected cleanly.")
        else:
            helper.log_warning(
                f"Unexpected disconnection from {host}:{port}  "
                f"rc={_mqtt_rc_value(reason_code)}.  "
                f"Will retry in {interval}s."
            )

    def on_subscribe(client, userdata, mid, reason_code_list, properties):
        del client, userdata, mid, properties
        granted_qos = [_mqtt_rc_value(rc) for rc in reason_code_list]
        helper.log_info(
            f"Subscription confirmed  topic={topic!r}  " f"granted_qos={granted_qos}"
        )

    def on_message(client, userdata, msg):
        """Decode payload and push a structured dict onto the event queue."""
        raw_payload = getattr(msg, "payload", b"")
        if raw_payload is not None and len(raw_payload) > _MAX_PAYLOAD_BYTES:
            _log_drop_warning(
                msg.topic,
                reason=(
                    f"MQTT payload of {len(raw_payload)} bytes exceeds the "
                    f"{_MAX_PAYLOAD_BYTES}-byte limit"
                ),
            )
            return
        payload_fields = _decode_payload(raw_payload)

        event_dict = {
            "broker": broker_name,
            "mqtt_host": host,
            "port": port,
            "topic": msg.topic,
            "qos": msg.qos,
            "retain": bool(msg.retain),
            **payload_fields,
        }
        event_bytes = _estimate_event_bytes(event_dict)
        with stats_lock:
            over_byte_budget = (
                runtime_stats["queued_bytes"] + event_bytes > queue_max_bytes
            )
            if not over_byte_budget:
                runtime_stats["queued_bytes"] += event_bytes
        if over_byte_budget:
            _log_drop_warning(msg.topic, reason="Event queue byte budget is full")
            return
        try:
            event_q.put_nowait((time.monotonic(), event_dict, event_bytes))
            queue_depth = _safe_qsize()
            with stats_lock:
                runtime_stats["messages_received"] += 1
            _update_queue_high_water(queue_depth)
        except queue.Full:
            with stats_lock:
                runtime_stats["queued_bytes"] -= event_bytes
            _log_drop_warning(msg.topic)

    # ── Build MQTT client ─────────────────────────────────────────────────
    client = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id=client_id,
        clean_session=True,
        protocol=mqtt.MQTTv311,
    )
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_subscribe = on_subscribe
    client.on_message = on_message

    # Anonymous access: only set credentials when username is non-empty.
    if username:
        client.username_pw_set(username, password or None)
        helper.log_debug(f"Using credentials for user '{username}'.")
    else:
        helper.log_debug("Connecting anonymously (no credentials).")

    # ── TLS / mTLS setup ──────────────────────────────────────────────────
    with _TLSSetup(broker_cfg) as tls:
        try:
            egress_writer = _build_egress_writer(
                helper=helper,
                ew=ew,
                output_mode=output_mode,
                sourcetype=sourcetype,
                index=index,
                hec_endpoint=hec_endpoint,
                hec_token=hec_token,
                hec_verify_tls=hec_verify_tls,
                hec_batch_max_events=hec_batch_max_events,
                hec_batch_max_bytes=hec_batch_max_bytes,
                hec_flush_interval_ms=hec_flush_interval_ms,
                hec_retry_max_attempts=hec_retry_max_attempts,
                hec_retry_backoff_ms=hec_retry_backoff_ms,
                hec_ca_file=hec_ca_file,
            )
        except (OSError, ssl.SSLError) as exc:
            helper.log_error(f"Cannot initialise HEC TLS settings: {exc}")
            return
        if tls.enabled:
            client.tls_set_context(tls.context)
            skip = _is_true(broker_cfg.get("skip_verify", "0"))
            helper.log_info(
                f"TLS enabled  skip_verify={skip}  "
                f"mTLS={'yes' if broker_cfg.get('client_cert','').strip() else 'no'}"
            )
        else:
            helper.log_debug("TLS disabled — plain TCP connection.")

        # ── Main loop ─────────────────────────────────────────────────────
        has_attempted_connection = False
        consecutive_failures = 0
        reconnect_sleep_seconds = float(interval)
        while not shutdown_evt.is_set():
            loop_had_error = False
            try:
                if has_attempted_connection:
                    _record_reconnect_attempt()
                else:
                    has_attempted_connection = True
                helper.log_info(f"Connecting to {host}:{port} …")
                client.connect(host, port, keepalive=60)
                consecutive_failures = 0
                reconnect_sleep_seconds = float(interval)
                with stats_lock:
                    runtime_stats["reconnect_consecutive_failures"] = 0
                    runtime_stats["reconnect_backoff_s"] = reconnect_sleep_seconds
                client.loop_start()

                # Drain the event queue, writing events to Splunk
                while not shutdown_evt.is_set():
                    try:
                        first_item = event_q.get(timeout=_QUEUE_GET_TIMEOUT_SECS)
                    except queue.Empty:
                        _maybe_log_health()
                        continue

                    pending_items = [first_item]
                    for _ in range(_QUEUE_DRAIN_BATCH_SIZE - 1):
                        try:
                            pending_items.append(event_q.get_nowait())
                        except queue.Empty:
                            break
                    with stats_lock:
                        runtime_stats["queued_bytes"] = max(
                            0,
                            runtime_stats["queued_bytes"]
                            - sum(item[2] for item in pending_items),
                        )

                    for enqueued_at, event_dict, _event_bytes in pending_items:
                        egress_writer.write(event_dict=event_dict, host=host, port=port)
                        _record_write(max(0.0, time.monotonic() - enqueued_at))

                    egress_writer.flush(force=False)
                    _maybe_log_health()

            except Exception as exc:
                loop_had_error = True
                consecutive_failures += 1
                reconnect_sleep_seconds = min(
                    _RECONNECT_BACKOFF_MAX_SECS,
                    max(
                        float(interval),
                        _RECONNECT_BACKOFF_BASE_SECS
                        * (2 ** (consecutive_failures - 1)),
                    ),
                )

                cooldown_applied = (
                    consecutive_failures >= _RECONNECT_COOLDOWN_FAILURE_THRESHOLD
                )
                if cooldown_applied:
                    reconnect_sleep_seconds = max(
                        reconnect_sleep_seconds, _RECONNECT_COOLDOWN_SECS
                    )

                with stats_lock:
                    runtime_stats[
                        "reconnect_consecutive_failures"
                    ] = consecutive_failures
                    runtime_stats["reconnect_backoff_s"] = reconnect_sleep_seconds
                    if cooldown_applied:
                        runtime_stats["reconnect_cooldowns"] += 1

                helper.log_error(
                    f"Error in MQTT loop for broker '{broker_name}': {exc}. "
                    f"consecutive_failures={consecutive_failures} "
                    f"next_retry_in_s={reconnect_sleep_seconds:.1f}"
                )
                if cooldown_applied:
                    helper.log_warning(
                        "Reconnect cooldown applied due to repeated failures "
                        f"threshold={_RECONNECT_COOLDOWN_FAILURE_THRESHOLD} "
                        f"cooldown_s={reconnect_sleep_seconds:.1f}"
                    )
            finally:
                # Always stop paho's network thread before sleeping / exiting
                try:
                    egress_writer.flush(force=True)
                    client.loop_stop()
                    client.disconnect()
                except Exception:
                    pass
            if not shutdown_evt.is_set():
                sleep_before_retry = (
                    reconnect_sleep_seconds if loop_had_error else float(interval)
                )
                helper.log_info(
                    f"Waiting {sleep_before_retry:.1f}s before reconnecting to "
                    f"{host}:{port}."
                )
                time.sleep(sleep_before_retry)
        egress_writer.close()

    _maybe_log_health(force=True)
    helper.log_info(f"MQTT input for broker '{broker_name}' stopped.")
