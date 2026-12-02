# Configuration and Events

TA-MQTT uses a two-step configuration model:

1. **Broker connections** (`Configuration → Broker Connections`) — how to reach an
   MQTT broker (host, port, optional credentials).
2. **Topic subscriptions** (`Inputs → MQTT Topic Subscription`) — which broker to
   use and which topic filter to subscribe to (wildcards supported).

Each subscription runs as its own modular-input process. It opens one MQTT
connection using the selected broker definition and subscribes to the configured
topic filter.

## Step 1 — Configure a Broker Connection

In Splunk Web:

1. Open the TA-MQTT app.
2. Go to `Configuration → Broker Connections`.
3. Create a broker entry.

Fields:

| Field | Required | Notes |
| --- | --- | --- |
| `name` | yes | Unique identifier referenced by subscriptions |
| `host` | yes | Hostname or IP |
| `port` | yes | Default `1883` (plain MQTT) |
| `username` | no | Leave empty for anonymous access |
| `password` | no | Leave empty for anonymous access; stored encrypted |

Broker names must start with a letter and contain only letters, digits, and
underscores.

### TLS / mTLS

Enable **Enable TLS/SSL** on the broker connection. Use port `8883` for typical TLS
brokers unless your environment uses another port.

| Field | Required | Notes |
| --- | --- | --- |
| `use_tls` | no | Encrypt the MQTT transport |
| `ca_cert` | no | PEM CA to verify the broker; empty uses the system trust store |
| `client_cert` / `client_key` | no | PEM pair for mutual TLS (mTLS); both required when using client auth |
| `skip_verify` | no | Skips server certificate validation; requires **Allow insecure TLS** under Configuration → Security (advanced) |

For lab brokers with self-signed certificates, enable **Allow insecure TLS** on the
Security tab before setting `skip_verify` on the broker.

## Step 2 — Create a Topic Subscription

In `Inputs → MQTT Topic Subscription`:

| Field | Required | Notes |
| --- | --- | --- |
| `name` | yes | Subscription name |
| `broker` | yes | Broker connection name from step 1 |
| `topic` | yes | MQTT topic filter (`#`, `+` wildcards) |
| `qos` | yes | `0`, `1`, or `2` |
| `index` | yes | Splunk destination index |
| `sourcetype` | no | Defaults to `mqtt:message` |
| `mqtt_client_id` | no | MQTT client ID; `AUTO` (default) derives one per input |
| `interval` | no | Seconds to wait before reconnecting after a connection loss (default `30`; non-numeric values fall back to `30`) |
| `queue_maxsize` | no | Bounded in-memory queue size (default `10000`); messages are dropped when full |
| `batch_mode` | no | `1` (default) sends batched NDJSON to HEC |
| `hec_endpoint` | no | HEC event endpoint (default `https://localhost:8088/services/collector/event`); must be https unless **Allow insecure TLS** is enabled |
| `hec_verify_tls` | no | Verify the HEC certificate (default on); disabling requires **Allow insecure TLS** |
| `hec_batch_max_events` | no | Max events per batch (default `500`) |
| `hec_batch_max_bytes` | no | Max bytes per batch (default `1048576`) |
| `hec_flush_interval_ms` | no | Flush a partial batch after this many ms (default `250`) |
| `hec_retry_max_attempts` | no | Delivery attempts per batch, minimum `1` (default `5`) |
| `hec_retry_backoff_ms` | no | Initial retry backoff in ms (default `200`), doubled per attempt up to 60s |

### Enable or disable a subscription

Each row shows a **Status** column (`Enabled` / `Disabled`). Click the status to
toggle the subscription without deleting it. When disabled, Splunk does not
launch the modular-input process — no MQTT connection and no message consumption.

## Runtime Architecture

Each `mqtt_subscriber` stanza runs as its own modular-input process.

- Loads broker connection settings from `ta_mqtt_mqtt_broker.conf`.
- Connects to the broker and subscribes to the configured topic filter.
- The MQTT client receives messages on paho-mqtt's network thread.
- Messages are queued into a bounded in-memory queue.
- The main thread drains that queue and sends batched NDJSON payloads to Splunk
  HEC (`batch_mode=1`, the default for all inputs).
- Per-input HEC tokens are provisioned automatically when a subscription is
  created. The token is not stored in `inputs.conf`; the input looks it up at
  runtime.
- Failed HEC batches are kept in a bounded retry buffer and retried with
  non-blocking exponential backoff. Batches still undelivered after
  `hec_retry_max_attempts` (or evicted when the buffer is full) are dropped and
  counted as failed.
- On SIGTERM/SIGINT the input flushes buffered events before exiting. A broker
  disconnect triggers the reconnect backoff/cooldown logic.
- Runtime health summaries are logged every 60 seconds.

## Event Format

TA-MQTT writes a JSON envelope for each MQTT message. The `payload` value is
stored as a string as received from MQTT (payloads over 256 KiB are truncated and
flagged with `payload_truncated` / `payload_original_bytes`). See
[Field Extraction Behavior](#field-extraction-behavior) for how JSON bodies are
handled.

```json
{
  "broker": "mc",
  "mqtt_host": "broker.example.com",
  "port": 1883,
  "topic": "home/devices/0123549ADEAA1D11EE/telemetry",
  "qos": 0,
  "retain": false,
  "payload": "{\"uv_index\":8.0,\"timestamp\":1773147645,\"v\":1}"
}
```

Additional event metadata is set outside the JSON payload when the event is
written to Splunk:

- `host`: broker host
- `source`: `mqtt://<host>:<port>/<topic>`
- `sourcetype`: `mqtt:message` by default
- `index`: subscription-configurable, defaults to `default`

## Field Extraction Behavior

For `sourcetype=mqtt:message`:

- `KV_MODE=json` extracts fields from `_raw`.
- **JSON MQTT bodies** (HEC default): the input sends the parsed MQTT JSON as the HEC
  `event` body. Splunk indexes it as `_raw` and `KV_MODE=json` extracts keys such as
  `temperature_celsius`, `humidity_percent`, etc. Envelope metadata (`broker`, `topic`,
  `payload`, `mqtt_host`, …) is sent via HEC `fields` and indexed alongside.
- **Non-JSON bodies**: the full envelope dict is sent as the HEC `event`.
- **Legacy envelope events**: use `spath` at search time if needed:

```spl
| spath input=payload path=temperature_celsius
```

Reload `props.conf` / `transforms.conf` without restarting Splunk:

```text
http://localhost:8000/en-US/debug/refresh
```

CIM aliases in `props.conf` (search-time, app TA-MQTT):

| CIM field | Source |
|-----------|--------|
| `dest` | FIELDALIAS from `mqtt_host` |
| `dest_port` | FIELDALIAS from `port` |
| `src`, `dvc` | 3rd topic segment (HEC ingest-time field; `REPORT-dvc` search-time fallback) |
| `app` | `broker` connection name (HEC ingest-time field) |
| `action` | 4th topic segment (HEC ingest-time field; `REPORT-mqtt_message_type` fallback) |
| `transport` | constant `mqtt` (HEC ingest-time field) |

## Search Examples

```spl
index=main sourcetype=mqtt:message
| stats latest(temperature_celsius) as temperature latest(humidity_percent) as humidity by topic
```

```spl
index=main sourcetype=mqtt:message
| table _time topic dvc temperature_celsius humidity_percent pressure_millibar illuminance_lux uv_index v
```

```spl
index=main sourcetype=mqtt:message
| table _time topic payload temp humidity state
```

## Runtime Health Logging

The input also emits periodic health summaries into the internal log stream.
These are not MQTT events; they are operational metrics for troubleshooting and
performance testing.

Important fields include:

- `recv_delta`
- `written_delta` (events confirmed delivered to HEC)
- `failed_delta` (events dropped after HEC delivery failed)
- `dropped_delta`
- `reconnect_delta`
- `reconnect_consecutive_failures`, `reconnect_backoff_s`, `reconnect_cooldowns`
- `queue_capacity`
- `queue_depth`
- `queue_high_water`
- `lag_avg_ms`
- `lag_max_ms`
- `idle_for_s`
- `last_dropped_topic` when applicable

## Security notes

- Topic-derived CIM fields (`dvc`, `src`, `action`, `app`) come from the MQTT topic and are controlled by the publisher; treat them as untrusted.
- The HEC token is not stored in `inputs.conf`; it is resolved at runtime. Remove any stale `hec_token` entries from existing `local/inputs.conf` files.
- `hec_endpoint` must use https unless `allow_insecure_tls` is enabled. Payloads over 256 KiB are truncated and flagged with `payload_truncated`.
