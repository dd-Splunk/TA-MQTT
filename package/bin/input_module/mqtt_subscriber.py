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
"""

from __future__ import annotations

import base64
import collections
import configparser
import functools
import json
import logging
import math
import os
import queue
import signal
import ssl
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
_DEFAULT_RECONNECT_INTERVAL_SECS = 30.0
# Per-message payload cap; larger payloads are truncated and flagged.
_MAX_PAYLOAD_BYTES = 256 * 1024
# Bound on batches kept for retry while HEC is unavailable (oldest dropped first).
_MAX_PENDING_RETRY_BYTES = 64 * 1024 * 1024
_CLOSE_DRAIN_TIMEOUT_SECS = 15.0
_HEC_REQUEST_TIMEOUT_SECS = 10
_HEC_RETRY_BACKOFF_MAX_SECS = 60.0


def _splunk_home() -> str:
    return os.environ.get("SPLUNK_HOME") or "/opt/splunk"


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
    splunk_home = _splunk_home()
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


@functools.lru_cache(maxsize=1)
def _insecure_tls_allowed() -> bool:
    """Return True when dev/lab insecure TLS overrides are explicitly enabled.

    Cached per process; changing the setting requires an input restart.
    """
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


def _parse_positive_int(raw_value: Any, field_name: str) -> int:
    """Parse and validate positive integer settings values."""
    try:
        parsed_value = int(str(raw_value).strip())
    except (ValueError, TypeError):
        raise ValueError(f"{field_name} must be a positive integer.")
    if parsed_value < 1:
        raise ValueError(f"{field_name} must be a positive integer.")
    return parsed_value


def _parse_interval(
    raw_value: Any, default: float = _DEFAULT_RECONNECT_INTERVAL_SECS
) -> float:
    """Parse the reconnect interval; fall back to *default* for -1, cron, junk."""
    try:
        parsed_value = float(str(raw_value).strip())
    except (ValueError, TypeError):
        return default
    if not math.isfinite(parsed_value) or parsed_value <= 0:
        return default
    return parsed_value


def _parse_port(raw_value: Any) -> int:
    """Parse a TCP port, requiring 1-65535."""
    try:
        port = int(str(raw_value).strip())
    except (ValueError, TypeError):
        raise ValueError(f"Invalid broker port: {raw_value!r}.")
    if not 1 <= port <= 65535:
        raise ValueError(f"Broker port must be between 1 and 65535, got {port}.")
    return port


def _validate_hec_endpoint(endpoint: str) -> str:
    """Return the stripped endpoint or raise ValueError when it is unsafe/invalid.

    https is required; plain http is accepted only when allow_insecure_tls=1.
    """
    endpoint = (endpoint or "").strip()
    try:
        parsed = urllib.parse.urlsplit(endpoint)
        hostname = parsed.hostname
        parsed.port  # noqa: B018 - raises ValueError for an invalid port
    except ValueError as exc:
        raise ValueError(f"HEC Endpoint is not a valid URL: {exc}") from exc
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not hostname:
        raise ValueError("HEC Endpoint must be an http(s) URL with a host name.")
    if parsed.username or parsed.password:
        raise ValueError("HEC Endpoint must not embed credentials.")
    if scheme == "http":
        _require_insecure_tls_allowed("Plain-http HEC Endpoint")
    return endpoint


@functools.lru_cache(maxsize=1)
def _splunk_mgmt_ssl_context() -> ssl.SSLContext:
    """Verified TLS context for the local Splunk management port.

    Trusts Splunk's own CA ($SPLUNK_HOME/etc/auth/cacert.pem) when present, so
    the session key is never sent over an unauthenticated connection. The
    hostname check is skipped because the default server cert is not issued
    for "localhost".
    """
    cafile = os.path.join(_splunk_home(), "etc", "auth", "cacert.pem")
    ctx = ssl.create_default_context(cafile=cafile if os.path.isfile(cafile) else None)
    ctx.check_hostname = False
    return ctx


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
    """Add CIM-oriented envelope fields for IoT / Network Traffic models.

    Security note: ``dvc``, ``src``, ``action`` and ``app`` are derived from the
    MQTT topic path and broker name, which are chosen by whoever publishes to
    the broker. Treat them as untrusted, publisher-controlled input in
    searches, correlation rules and notable-event logic.
    """
    topic = str(fields.get("topic", "") or "")
    parts = topic.split("/")

    if len(parts) >= 4 and parts[2].isalnum():
        fields["dvc"] = parts[2]
        fields["src"] = parts[2]

    if len(parts) >= 4 and parts[3]:
        fields["mqtt_message_type"] = parts[3]
        fields["action"] = parts[3]

    broker = fields.get("broker")
    if broker:
        fields["app"] = broker

    fields["transport"] = "mqtt"
    return fields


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
    # Keep audit copy but avoid indexing the same JSON twice (event body + payload field).
    payload_text = envelope.pop("payload", "")
    if payload_text:
        envelope["mqtt_payload"] = payload_text
    return parsed_body, envelope


def _get_broker_config(helper, broker_name: str) -> Dict[str, str]:
    """
    Retrieve a broker stanza from ``ta_mqtt_mqtt_broker.conf`` via the
    Splunk management REST API.  The session key is provided by the UCC
    helper context and is only sent over a verified TLS connection.
    """
    conf_name = "ta_mqtt_mqtt_broker"
    path = (
        f"/servicesNS/nobody/TA-MQTT/configs/conf-{conf_name}/"
        f"{urllib.parse.quote(broker_name, safe='')}?output_mode=json"
    )
    not_found = ValueError(
        f"Broker '{broker_name}' not found in {conf_name}.conf.  "
        "Please create it on the Configuration → MQTT Brokers page."
    )
    try:
        response = _splunk_rest_json(helper, "GET", path)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise not_found from exc
        raise

    entries = response.get("entry") or []
    if not entries:
        raise not_found
    content = dict(entries[0].get("content", {}))
    # Remove Splunk internal metadata keys (eai:acl, eai:appName, ...)
    return {k: v for k, v in content.items() if not k.startswith("eai:")}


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
        context=_splunk_mgmt_ssl_context(),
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
        stanza_name = raw_stanza_names
    else:
        try:
            stanza_name = next(iter(raw_stanza_names))
        except (StopIteration, TypeError):
            stanza_name = ""
    stanza_name = str(stanza_name or "").strip()
    if not stanza_name:
        raise RuntimeError("Unable to determine the input stanza name.")
    return stanza_name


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
) -> str:
    """Return the active per-input HEC token, provisioning it when missing.

    The token is resolved from Splunk at runtime and never persisted in
    inputs.conf.
    """
    actual_token = _lookup_hec_token(helper, stanza_name)
    if not actual_token:
        actual_token = _create_hec_token(helper, stanza_name, index, sourcetype)
        if not actual_token:
            raise RuntimeError(
                f"Failed to provision a Splunk HEC token for input '{stanza_name}'."
            )
        helper.log_info(f"Provisioned Splunk HEC token for input '{stanza_name}'.")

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
        for path in self._tmp_files:
            try:
                os.unlink(path)
            except OSError:
                pass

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
            cert_path = self._write_tmp(client_cert, suffix=".cert.pem")
            key_path = self._write_tmp(client_key, suffix=".key.pem")
            ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
            logger.debug("Loaded client certificate and private key for mTLS.")
        elif client_cert or client_key:
            raise ValueError(
                "Both 'Client Certificate' and 'Client Private Key' must be "
                "provided together for mTLS.  Only one of them is set."
            )

        return ctx


class _EgressWriter:
    """Abstract egress writer interface for output strategy selection."""

    events_sent = 0
    events_failed = 0

    def write(self, event_dict: Dict[str, Any], host: str, port: int) -> None:
        raise NotImplementedError

    def flush(self, force: bool = False) -> bool:
        del force
        return False

    def close(self) -> None:
        self.flush(force=True)


class _ModInputSingleEventWriter(_EgressWriter):
    """Current behavior: write each event individually via ew.write_event."""

    def __init__(self, helper, ew, sourcetype: str, index: str) -> None:
        self._helper = helper
        self._ew = ew
        self._sourcetype = sourcetype
        self._index = index
        self.events_sent = 0
        self.events_failed = 0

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
        self.events_sent += 1


class _PendingBatch:
    """A serialized HEC batch waiting for (re)delivery."""

    __slots__ = ("payload", "events", "attempts", "next_attempt")

    def __init__(self, payload: bytes, events: int) -> None:
        self.payload = payload
        self.events = events
        self.attempts = 0
        self.next_attempt = 0.0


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
    ) -> None:
        self._helper = helper
        self._endpoint = endpoint
        self._token = token
        self._verify_tls = verify_tls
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

        # Batches awaiting (re)delivery, oldest first. Bounded by
        # _MAX_PENDING_RETRY_BYTES so a long HEC outage cannot exhaust memory.
        self._pending: "collections.deque[_PendingBatch]" = collections.deque()
        self._pending_bytes = 0

        self._hec_batches_sent = 0
        self._hec_batches_failed = 0
        self._hec_events_sent = 0
        self._hec_events_failed = 0
        self._hec_retries = 0
        self._closed = False
        self._close_calls = 0

    @property
    def events_sent(self) -> int:
        return self._hec_events_sent

    @property
    def events_failed(self) -> int:
        return self._hec_events_failed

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

        if not self._buffer_lines:
            # Start the flush timer when the first event of a batch arrives.
            self._last_flush_monotonic = time.monotonic()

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
        ctx = ssl.create_default_context()
        if not self._verify_tls:
            # Gated by allow_insecure_tls at collect_events(); dev/lab only.
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _post(self, payload: bytes) -> None:
        """Send one payload to HEC once; raise on any transport/HEC error."""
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
        with urllib.request.urlopen(
            request,
            timeout=_HEC_REQUEST_TIMEOUT_SECS,
            context=self._build_ssl_context(),
        ) as response:
            status_code = response.getcode()
            response_body = response.read().decode("utf-8", errors="replace")

        if status_code != 200:
            raise RuntimeError(
                f"HEC HTTP status={status_code} body={response_body[:300]}"
            )

        parsed_response = json.loads(response_body)
        if int(parsed_response.get("code", 1)) != 0:
            raise RuntimeError(
                "HEC application error "
                f"code={parsed_response.get('code')} "
                f"text={parsed_response.get('text')}"
            )

    def _drop_batch(self, batch: _PendingBatch, reason: str) -> None:
        self._hec_batches_failed += 1
        self._hec_events_failed += batch.events
        self._helper.log_error(
            f"HEC batch dropped events={batch.events} reason={reason}"
        )

    def _enqueue(self, payload: bytes, events: int) -> None:
        self._pending.append(_PendingBatch(payload, events))
        self._pending_bytes += len(payload)
        while self._pending_bytes > _MAX_PENDING_RETRY_BYTES and len(self._pending) > 1:
            oldest = self._pending.popleft()
            self._pending_bytes -= len(oldest.payload)
            self._drop_batch(oldest, "retry buffer full")

    def _drain_pending(self, ignore_schedule: bool = False) -> None:
        """Send due batches in order without sleeping.

        Stops at the first failure so ordering is preserved; failed batches are
        retried on later calls with exponential backoff until
        ``retry_max_attempts`` is exhausted.
        """
        while self._pending:
            batch = self._pending[0]
            if not ignore_schedule and batch.next_attempt > time.monotonic():
                return
            try:
                self._post(batch.payload)
            except Exception as exc:
                batch.attempts += 1
                if batch.attempts >= self._retry_max_attempts:
                    self._pending.popleft()
                    self._pending_bytes -= len(batch.payload)
                    self._drop_batch(
                        batch, f"retries exhausted attempts={batch.attempts} error={exc}"
                    )
                else:
                    self._hec_retries += 1
                    backoff_seconds = min(
                        _HEC_RETRY_BACKOFF_MAX_SECS,
                        (self._retry_backoff_ms * (2 ** (batch.attempts - 1)))
                        / 1000.0,
                    )
                    batch.next_attempt = time.monotonic() + backoff_seconds
                    self._helper.log_warning(
                        f"HEC batch send failed; will retry in {backoff_seconds:.2f}s "
                        f"events={batch.events} attempt={batch.attempts} error={exc}"
                    )
                return

            self._pending.popleft()
            self._pending_bytes -= len(batch.payload)
            self._hec_batches_sent += 1
            self._hec_events_sent += batch.events
            self._helper.log_debug(
                f"HEC batch sent events={batch.events} bytes={len(batch.payload)} "
                f"retries_total={self._hec_retries}"
            )

    def flush(self, force: bool = False) -> bool:
        """Deliver pending batches and, when due, the current buffer.

        Never sleeps. Returns True if the buffer was turned into a batch.
        """
        self._drain_pending()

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
        self._buffer_lines = []
        self._buffer_bytes = 0
        self._last_flush_monotonic = time.monotonic()

        self._enqueue(("\n".join(lines) + "\n").encode("utf-8"), len(lines))
        self._drain_pending()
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
            deadline = time.monotonic() + _CLOSE_DRAIN_TIMEOUT_SECS
            while self._pending and time.monotonic() < deadline:
                self._drain_pending(ignore_schedule=True)
                if self._pending:
                    time.sleep(min(1.0, self._retry_backoff_ms / 1000.0))
            while self._pending:
                abandoned = self._pending.popleft()
                self._pending_bytes -= len(abandoned.payload)
                self._drop_batch(abandoned, "undelivered at shutdown")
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

    # Reconnect interval is validated by the REST handler (-1, decimals and cron
    # are accepted by UCC); the runtime falls back to a default for non-positive
    # or non-numeric values.

    batch_mode = _is_true(params.get("batch_mode", "1"))
    output_mode = "hec_batch" if batch_mode else "modinput_single_event"

    if output_mode == "hec_batch":
        hec_endpoint = str(params.get("hec_endpoint", "")).strip()
        if not hec_endpoint:
            raise ValueError(
                "HEC Endpoint is required when Batch Output Mode is enabled."
            )
        _validate_hec_endpoint(hec_endpoint)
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
    topic = helper.get_arg("topic") or "#"
    qos = int(helper.get_arg("qos") or 0)
    sourcetype = helper.get_arg("sourcetype") or "mqtt:message"
    index = helper.get_arg("index") or "default"
    batch_mode_enabled = _is_true(helper.get_arg("batch_mode") or "1")
    output_mode = "hec_batch" if batch_mode_enabled else "modinput_single_event"

    hec_endpoint = (
        helper.get_arg("hec_endpoint")
        or "https://localhost:8088/services/collector/event"
    ).strip()
    hec_token = ""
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
    interval = _parse_interval(helper.get_arg("interval"))
    stanza_name = _get_input_stanza_name(helper)

    # Derive a unique, deterministic client ID from the input stanza name
    # when the user has not specified one explicitly.
    if not client_id:
        client_id = f"splunk-ta-mqtt-{stanza_name}"

    if output_mode == "hec_batch":
        try:
            hec_endpoint = _validate_hec_endpoint(hec_endpoint)
            hec_token = _ensure_runtime_hec_token(
                helper=helper,
                stanza_name=stanza_name,
                index=index,
                sourcetype=sourcetype,
            )
        except Exception as exc:
            helper.log_error(f"Unable to configure HEC output: {exc}")
            return

    helper.log_info(
        f"Starting MQTT input  broker={broker_name!r}  topic={topic!r}  "
        f"qos={qos}  client_id={client_id!r}  batch_mode={'1' if batch_mode_enabled else '0'} "
        f"queue_maxsize={queue_maxsize}"
    )

    # ── Broker configuration ──────────────────────────────────────────────
    try:
        broker_cfg = _get_broker_config(helper, broker_name)
    except Exception as exc:
        helper.log_error(f"Cannot load broker configuration: {exc}")
        return

    host = broker_cfg.get("host", "localhost").strip()
    try:
        port = _parse_port(broker_cfg.get("port", "1883"))
    except ValueError as exc:
        helper.log_error(f"Invalid broker configuration: {exc}")
        return
    username = (broker_cfg.get("username", "") or "").strip()
    password = (broker_cfg.get("password", "") or "").strip()

    # ── Thread-safe event queue ───────────────────────────────────────────
    # MQTT callbacks run in paho's network thread; Splunk's ew.write_event()
    # should only be called from the main thread → use a queue.
    event_q: "queue.Queue[Tuple[float, Dict[str, Any]]]" = queue.Queue(
        maxsize=queue_maxsize
    )

    shutdown_evt = threading.Event()
    disconnected_evt = threading.Event()
    stats_lock = threading.Lock()
    runtime_stats: Dict[str, Any] = {
        "messages_received": 0,
        "messages_written": 0,
        "messages_failed": 0,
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
        "last_logged_failed": 0,
        "last_logged_dropped": 0,
        "last_logged_reconnects": 0,
        "lag_window_count": 0,
        "lag_window_sum": 0.0,
        "lag_window_max": 0.0,
        "last_drop_warning": 0.0,
        "suppressed_drop_warnings": 0,
        "last_dropped_topic": None,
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

    def _record_lag(lag_seconds: float) -> None:
        now_monotonic = time.monotonic()
        with stats_lock:
            runtime_stats["lag_window_count"] += 1
            runtime_stats["lag_window_sum"] += lag_seconds
            runtime_stats["lag_window_max"] = max(
                runtime_stats["lag_window_max"], lag_seconds
            )
            runtime_stats["last_write_monotonic"] = now_monotonic

    def _sync_egress_counts() -> None:
        # Written/failed reflect confirmed delivery, not merely buffered events.
        with stats_lock:
            runtime_stats["messages_written"] = egress_writer.events_sent
            runtime_stats["messages_failed"] = egress_writer.events_failed

    def _record_reconnect_attempt() -> None:
        with stats_lock:
            runtime_stats["reconnect_attempts"] += 1

    def _log_drop_warning(topic_name: str) -> None:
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
                "Event queue is full; dropping MQTT message on "
                f"topic={topic_name!r}.{suppressed_suffix} "
                f"queue_high_water={queue_high_water}. Consider increasing "
                "throughput or reducing topic breadth."
            )

    def _maybe_log_health(force: bool = False) -> None:
        _sync_egress_counts()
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
            failed_delta = (
                runtime_stats["messages_failed"] - runtime_stats["last_logged_failed"]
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

            runtime_stats["last_health_log"] = now_monotonic
            runtime_stats["last_logged_received"] = runtime_stats["messages_received"]
            runtime_stats["last_logged_written"] = runtime_stats["messages_written"]
            runtime_stats["last_logged_failed"] = runtime_stats["messages_failed"]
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
            f"written_delta={written_delta} failed_delta={failed_delta} "
            f"dropped_delta={dropped_delta} "
            f"reconnect_delta={reconnect_delta} queue_depth={queue_depth} "
            f"queue_capacity={queue_maxsize} "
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
                "Leaving the drain loop to reconnect with backoff."
            )
        # Wake the drain loop so the outer reconnect/backoff logic engages
        # instead of relying on paho's unbounded auto-reconnect.
        disconnected_evt.set()

    def on_subscribe(client, userdata, mid, reason_code_list, properties):
        del client, userdata, mid, properties
        granted_qos = [_mqtt_rc_value(rc) for rc in reason_code_list]
        helper.log_info(
            f"Subscription confirmed  topic={topic!r}  " f"granted_qos={granted_qos}"
        )

    def on_message(client, userdata, msg):
        """Decode payload and push a structured dict onto the event queue."""
        payload_bytes = getattr(msg, "payload", b"")
        truncation_fields: Dict[str, Any] = {}
        if isinstance(payload_bytes, (bytes, bytearray)) and (
            len(payload_bytes) > _MAX_PAYLOAD_BYTES
        ):
            truncation_fields = {
                "payload_truncated": True,
                "payload_original_bytes": len(payload_bytes),
            }
            payload_bytes = bytes(payload_bytes[:_MAX_PAYLOAD_BYTES])
        payload_fields = _decode_payload(payload_bytes)

        event_dict = {
            "broker": broker_name,
            "mqtt_host": host,
            "port": port,
            "topic": msg.topic,
            "qos": msg.qos,
            "retain": bool(msg.retain),
            **payload_fields,
            **truncation_fields,
        }
        try:
            event_q.put_nowait((time.monotonic(), event_dict))
            queue_depth = _safe_qsize()
            with stats_lock:
                runtime_stats["messages_received"] += 1
            _update_queue_high_water(queue_depth)
        except queue.Full:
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
        )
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
        def _request_shutdown(signum, frame):
            del frame
            helper.log_info(f"Received signal {signum}; shutting down.")
            shutdown_evt.set()

        previous_handlers = {}
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                previous_handlers[sig] = signal.signal(sig, _request_shutdown)
            except ValueError:
                # Not the main thread; the host process owns signal handling.
                pass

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
                disconnected_evt.clear()
                client.connect(host, port, keepalive=60)
                consecutive_failures = 0
                reconnect_sleep_seconds = float(interval)
                with stats_lock:
                    runtime_stats["reconnect_consecutive_failures"] = 0
                    runtime_stats["reconnect_backoff_s"] = reconnect_sleep_seconds
                client.loop_start()

                # Drain the event queue, writing events to Splunk
                while not shutdown_evt.is_set() and not disconnected_evt.is_set():
                    try:
                        first_enqueued_at, first_event_dict = event_q.get(
                            timeout=_QUEUE_GET_TIMEOUT_SECS
                        )
                    except queue.Empty:
                        # Quiet topic: still flush partial batches by time and
                        # retry any batches HEC previously rejected.
                        egress_writer.flush(force=False)
                        _maybe_log_health()
                        continue

                    pending_items = [(first_enqueued_at, first_event_dict)]
                    for _ in range(_QUEUE_DRAIN_BATCH_SIZE - 1):
                        try:
                            pending_items.append(event_q.get_nowait())
                        except queue.Empty:
                            break

                    for enqueued_at, event_dict in pending_items:
                        egress_writer.write(event_dict=event_dict, host=host, port=port)
                        _record_lag(max(0.0, time.monotonic() - enqueued_at))

                    egress_writer.flush(force=False)
                    _maybe_log_health()

                if disconnected_evt.is_set() and not shutdown_evt.is_set():
                    raise ConnectionError(f"Lost connection to {host}:{port}")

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
                # Always stop paho's network thread before sleeping / exiting.
                # Buffered events stay in the writer and are flushed by time
                # (or on close) rather than forcing a full retry cycle here.
                try:
                    client.loop_stop()
                except Exception as stop_exc:
                    helper.log_warning(f"Error stopping MQTT network loop: {stop_exc}")
                try:
                    client.disconnect()
                except Exception as disc_exc:
                    helper.log_debug(f"Error during MQTT disconnect: {disc_exc}")
            if not shutdown_evt.is_set():
                sleep_before_retry = (
                    reconnect_sleep_seconds if loop_had_error else float(interval)
                )
                helper.log_info(
                    f"Waiting {sleep_before_retry:.1f}s before reconnecting to "
                    f"{host}:{port}."
                )
                # Interruptible by SIGTERM/SIGINT; keep flushing during outages.
                wait_deadline = time.monotonic() + sleep_before_retry
                while not shutdown_evt.is_set():
                    remaining = wait_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    shutdown_evt.wait(min(remaining, _QUEUE_GET_TIMEOUT_SECS))
                    try:
                        egress_writer.flush(force=False)
                    except Exception as flush_exc:
                        helper.log_warning(f"Flush during reconnect wait failed: {flush_exc}")
        try:
            egress_writer.close()
        finally:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)

    _maybe_log_health(force=True)
    helper.log_info(f"MQTT input for broker '{broker_name}' stopped.")
