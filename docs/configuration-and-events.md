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
| `port` | yes | Default `1883` (plain MQTT); typically `8883` with TLS |
| `username` | no | Leave empty for anonymous access. Requires **Enable TLS/SSL** unless plaintext credentials are explicitly allowed (see below) |
| `password` | no | Leave empty for anonymous access; stored encrypted in Splunk credential storage and decrypted only by the input at runtime |

Broker names must start with a letter and contain only letters, digits, and
underscores.

When `username` is set and `use_tls` is off, the input refuses to connect and
logs an error, so credentials are never sent over plain TCP by default. For
dev/lab brokers only, enable **Allow plaintext MQTT credentials (dev/lab)** under
Configuration → Security (advanced) (`allow_plaintext_credentials = 1` in
`ta_mqtt_settings.conf` `[security]`); the input then logs a warning at every
start. Anonymous connections (no username) are not affected.

### TLS / mTLS

Enable **Enable TLS/SSL** on the broker connection. Use port `8883` for typical TLS
brokers unless your environment uses another port.

| Field | Required | Notes |
| --- | --- | --- |
| `use_tls` | no | Encrypt the MQTT transport |
| `ca_cert` | no | PEM CA to verify the broker; empty uses the system trust store |
| `client_cert` / `client_key` | no | PEM pair for mutual TLS (mTLS); both required when using client auth. `client_key` is stored encrypted |
| `skip_verify` | no | Skips server certificate validation; requires **Allow insecure TLS** under Configuration → Security (advanced) |

For lab brokers with self-signed certificates, enable **Allow insecure TLS** on the
Security tab before setting `skip_verify` on the broker.

For mTLS, the client certificate and private key are written to temporary files
(mode `0600`) only so that Python's `ssl` module can load them. Both files are
deleted immediately after the key is loaded into the TLS context, including when
loading fails; the key does not stay on disk while the input runs. If the stored
private key cannot be decrypted (the masked value `******` is returned), the
input refuses to start instead of using the mask.

## Step 2 — Create a Topic Subscription

In `Inputs → MQTT Topic Subscription`:

| Field | Required | Notes |
| --- | --- | --- |
| `name` | yes | Subscription name |
| `broker` | yes | Broker connection name from step 1 |
| `topic` | yes | MQTT topic filter (`#`, `+` wildcards). No default: set it explicitly; use `#` only on trusted brokers |
| `qos` | yes | `0`, `1`, or `2` |
| `index` | yes | Splunk destination index |
| `sourcetype` | no | Defaults to `mqtt:message` |

Advanced HEC fields (hidden on the create/edit form; defaults in
`default/inputs.conf`):

| Field | Default | Notes |
| --- | --- | --- |
| `hec_endpoint` | `https://localhost:8088/services/collector/event` | Must be `https://`. `http://` is accepted only with `allow_insecure_tls = 1` (a warning is logged). URLs with embedded credentials (`user:pass@`), other schemes (`file://`, `ftp://`, …), whitespace or control characters, a `#fragment`, or an invalid port are rejected. HTTP redirects are not followed |
| `hec_token` | auto-provisioned | Created per input (`ta_mqtt_<input name>`) when the subscription is saved. Stored encrypted in Splunk credential storage, never displayed in the UI (not part of the input details panel) |
| `hec_verify_tls` | `1` | `0` requires `allow_insecure_tls = 1` |
| `hec_ca_file` | empty | Optional absolute path to an existing PEM CA bundle, trusted in addition to the system store. When empty, `$SPLUNK_HOME/etc/auth/cacert.pem` is used if present. When one of these CA files is in use and the endpoint is loopback (`localhost`, `127.0.0.0/8`, `::1`), the chain is verified but the host name is not; other hosts are fully verified |

Inputs created before this change may hold a plaintext `hec_token` in
`local/inputs.conf`. The UCC REST handler moves it into Splunk credential storage
and replaces it with `******` the first time the inputs are listed (Inputs page
or input start); no manual step is required.

### Enable or disable a subscription

Each row shows a **Status** column (`Enabled` / `Disabled`). Click the status to
toggle the subscription without deleting it. When disabled, Splunk does not
launch the modular-input process — no MQTT connection and no message consumption.

## Runtime Architecture

Each `mqtt_subscriber` stanza runs as its own modular-input process.

- Loads broker connection settings from `ta_mqtt_mqtt_broker.conf` and decrypts
  `password` / `client_key` from Splunk credential storage.
- Connects to the broker and subscribes to the configured topic filter.
- The MQTT client receives messages on paho-mqtt's network thread.
- Payloads larger than 1 MiB (1,048,576 bytes) are dropped with a rate-limited
  warning.
- Messages are queued into an in-memory queue bounded both by item count
  (`queue_maxsize`, default `10000`) and by an approximate byte budget of 64 MiB
  (string fields of the event, including `payload`, `payload_base64` and
  `topic`). When either limit is reached, new messages are dropped.
- The main thread drains that queue and sends batched NDJSON payloads to Splunk
  HEC (`batch_mode=1`, the default for all inputs). HTTP redirects from the HEC
  endpoint are refused, and HEC error logs include only the HTTP status or the
  HEC `code` plus at most 100 characters of its `text`, never the response body.
- Per-input HEC tokens are provisioned automatically when a subscription is
  created or edited. At start, the input looks up the active token from
  Splunk's HTTP Event Collector configuration and uses it; it does not write the
  token back to `inputs.conf`.
- Runtime health summaries are logged every 60 seconds.

## Event Format

TA-MQTT writes a JSON envelope for each MQTT message. The `payload` value is
stored as a string exactly as received from MQTT. The add-on does not parse the
payload into indexed fields during ingestion.

```json
{
  "broker": "mc",
  "mqtt_host": "192.168.1.21",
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

Champs CIM dans `props.conf` (search-time, app TA-MQTT) :

| Champ CIM | Événements JSON (HEC `fields`) | Événements non-JSON (enveloppe complète en `_raw`) |
|-----------|--------------------------------|-----------------------------------------------------|
| `dest` | FIELDALIAS ← `mqtt_host` | FIELDALIAS ← `mqtt_host` (via `KV_MODE=json`) |
| `dest_port` | FIELDALIAS ← `port` | FIELDALIAS ← `port` (via `KV_MODE=json`) |
| `src`, `dvc` | champ indexé à l'ingest (3ᵉ segment du topic) | `EVAL` de repli : 3ᵉ segment du topic |
| `action`, `mqtt_message_type` | champ indexé à l'ingest (4ᵉ segment du topic) | `EVAL` de repli : 4ᵉ segment du topic |
| `app` | champ indexé à l'ingest (nom de connexion `broker`) | non renseigné (pas de repli search-time) |
| `transport` | champ indexé à l'ingest (constante `mqtt`) | non renseigné (pas de repli search-time) |

Règles appliquées à l'ingest **et** par les `EVAL` de repli (identiques) :

- le topic doit avoir au moins 4 segments (`a/b/<dvc>/<type>[/…]`) : `home/livingroom/temperature`
  (3 segments) ne produit ni `dvc`/`src` ni `action`/`mqtt_message_type` ;
- `dvc`/`src` : 3ᵉ segment, uniquement alphanumérique ASCII (`[A-Za-z0-9]`) et ≤ 64 caractères ;
- `action`/`mqtt_message_type` : 4ᵉ segment, uniquement s'il correspond à
  `[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}`.

Exemples : `home/devices/0123549ADEAA1D11EE/telemetry` → `dvc`=`src`=`0123549ADEAA1D11EE`,
`action`=`mqtt_message_type`=`telemetry` ; `factory/line1/sensor/x` → `dvc`=`src`=`sensor`,
`action`=`mqtt_message_type`=`x`.

Les segments de topic sont contrôlés par l'éditeur MQTT : un segment hors de ces
règles (Unicode, espaces, `=`, longueur > 64…) n'alimente pas ces champs.

Notes de conception et limites :

- Les replis sont des champs calculés `EVAL-<champ> = coalesce(<champ>, …)` et non des
  `EXTRACT`/`REPORT` : `topic` n'existe pour les événements non-JSON qu'après
  `KV_MODE=json`, donc après les extractions `EXTRACT`/`REPORT`. Les champs calculés
  sont évalués après toutes les extractions ; la valeur indexée ou déjà extraite est
  conservée, et un `topic` absent donne simplement un champ vide. `transforms.conf`
  ne définit donc plus aucune transformation.
- Les quatre `EVAL` sont volontairement autonomes (ils ne dépendent pas les uns des autres).
- `app` et `transport` n'ont pas de repli search-time : ils n'existent que pour les
  événements JSON (indexés à l'ingest).
- Le add-on ne fournit ni `eventtypes.conf` ni `tags.conf` : il n'alimente donc
  **pas** les data models CIM (Network Traffic, Interprocess Messaging), qui
  exigent des event types et tags (par ex. `network` / `communicate`). Les champs
  ci-dessus sont alignés sur les noms CIM, mais pour alimenter un data model il faut
  définir eventtypes/tags dans une app d'environnement. `app.manifest` ne déclare
  donc aucune conformité CIM.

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
- `written_delta`
- `dropped_delta`
- `reconnect_delta`
- `queue_depth`
- `queue_high_water`
- `queue_bytes` (approximate bytes currently queued) and `queue_max_bytes`
  (byte budget, 64 MiB)
- `lag_avg_ms`
- `lag_max_ms`
- `idle_for_s`
- `last_dropped_topic` when applicable (truncated to 200 characters)

The `Starting MQTT input` line also logs `queue_maxsize` and
`max_payload_bytes` (1048576).
