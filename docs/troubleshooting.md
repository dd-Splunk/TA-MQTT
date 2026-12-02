# Troubleshooting

## Build fails with `ucc-gen` not found

Use the virtual environment binary directly:

```bash
APP_VERSION=$(python3 -c 'import json; print(json.load(open("package/app.manifest", encoding="utf-8"))["info"]["id"]["version"])')
./.venv/bin/ucc-gen build --python-binary-name ./.venv/bin/python --ta-version "$APP_VERSION" --overwrite
```

## Build fails when `output/TA-MQTT` already exists

Stop Splunk before deleting output folder:

```bash
docker compose stop splunk
rm -rf output/TA-MQTT
```

Then rebuild with `--overwrite`:

```bash
APP_VERSION=$(python3 -c 'import json; print(json.load(open("package/app.manifest", encoding="utf-8"))["info"]["id"]["version"])')
./.venv/bin/ucc-gen build --python-binary-name ./.venv/bin/python --ta-version "$APP_VERSION" --overwrite
```

## Configuration or Inputs returns HTTP 400

If saving a subscription fails with an error message (typically HTTP 400), the
input settings were rejected by validation. Messages added by the security
hardening:

- `HEC Endpoint must use https://. Plain http:// requires allow_insecure_tls=1 (dev/lab only).`
- `HEC Endpoint must be an https:// URL.` (other schemes such as `file://`)
- `HEC Endpoint must not contain embedded credentials.` or
  `HEC Endpoint must include a host name and no embedded credentials.` (`user:pass@host`)
- `HEC Endpoint must include a host name.`, `HEC Endpoint is not a valid URL.`,
  `HEC Endpoint must not contain whitespace or control characters.`,
  `HEC Endpoint must not contain a URL fragment.`
- `HEC CA Certificate File must be an absolute path.` /
  `HEC CA Certificate File does not exist or is not a file.`
- `HEC Endpoint must be an https:// URL without embedded credentials.` (UI form check)

Fix the `hec_endpoint` / `hec_ca_file` values and save again.

If the page itself fails to load with HTTP 400, Splunk is usually serving an
incomplete add-on build. The UCC views
(`configuration.xml`, `inputs.xml`) reference `TA-MQTT:/templates/base.html`, but
that template lives under `appserver/`.

Check inside the container:

```bash
docker compose exec splunk ls /opt/splunk/etc/apps/TA-MQTT/appserver/templates/base.html
```

If the file is missing:

1. `docker compose stop splunk`
2. `rm -rf output/TA-MQTT`
3. Rebuild with `ucc-gen build ... --overwrite`
4. Confirm `output/TA-MQTT/appserver/static/js/build/ConfigurationPage.*.js` exists
5. `docker compose up -d splunk`

## "Default Views" shows many duplicate Splunk views

On Splunk 10.x, the Search page can show a **Default Views** picker that lists
views from the whole Splunk instance (Analytics, Datasets, Dashboards, etc.), not
only TA-MQTT navigation items. That list is expected Splunk UI behavior.

TA-MQTT's own navigation (from `default.xml`) contains only:

- Brokers (default)
- Subscriptions
- Monitoring Dashboard
- Search

Use the app launcher tabs or open `/app/TA-MQTT/configuration` directly. Setting
`meta.defaultView` to `configuration` in `globalConfig.json` makes the app open on
Configuration instead of Search after rebuild.

## App does not appear in Splunk launcher

Verify the app visibility flag in `default/app.conf`:

```ini
[ui]
is_visible = 1
```

Using textual booleans can make Splunk REST report the app as non-visible.

## Add-on UI shows XML parse or REST handler errors

Check app Python path bootstrap in:

- `package/bin/import_declare_test.py`

Ensure the add-on `lib` path is included correctly.

## MQTT events do not appear in search

1. Confirm input is enabled in app UI.
2. Check broker reachability and credentials.
3. Verify sourcetype and index in input settings.
4. Search broader first:

```spl
index=* sourcetype="mqtt:message" earliest=-24h | stats count by index sourcetype
```

## MQTT input appears slow or drops messages

The modular input emits periodic runtime summary lines into the TA-specific log
file at `/opt/splunk/var/log/splunk/ta_mqtt_mqtt_subscriber.log`.
Look for messages starting with `MQTT runtime summary`.

Example local inspection:

```bash
docker compose exec -T --user 0 splunk bash -lc "tail -n 50 /opt/splunk/var/log/splunk/ta_mqtt_mqtt_subscriber.log"
```

Useful fields:

- `recv_delta`: messages received from the broker during the summary window
- `written_delta`: messages successfully written to Splunk during the window
- `dropped_delta`: messages dropped during the window (queue full, byte budget full, or payload too large)
- `reconnect_delta`: reconnect attempts during the window
- `queue_depth`: queue depth at the moment of logging
- `queue_bytes`: approximate bytes currently held in the queue
- `queue_max_bytes`: queue byte budget (64 MiB)
- `queue_high_water`: highest observed queue depth since process start
- `lag_avg_ms`: average enqueue-to-write delay in milliseconds for the window
- `lag_max_ms`: worst enqueue-to-write delay in milliseconds for the window
- `idle_for_s`: seconds since the last successful event write
- `last_dropped_topic`: most recent dropped topic name (truncated to 200 characters)

Drop warnings are rate-limited (one every 30 seconds, with a `suppressed=` count)
and start with the reason:

- `Event queue is full; dropping MQTT message ...` — `queue_maxsize` items reached
- `Event queue byte budget is full; dropping MQTT message ...` — `queue_bytes` would exceed `queue_max_bytes`
- `MQTT payload of <n> bytes exceeds the 1048576-byte limit; dropping MQTT message ...` — single payload larger than 1 MiB; reduce the payload size at the publisher

How to interpret them:

- High `recv_delta` with lower `written_delta` means the writer path is falling behind.
- Rising `queue_high_water` means sustained pressure even if `dropped_delta` is still zero.
- Non-zero `dropped_delta` means the input has exceeded its current throughput capacity.
- High `lag_avg_ms` or `lag_max_ms` means events are waiting in the queue too long before being written.
- Repeated `reconnect_delta` increases suggest broker instability or connection churn.

If queue pressure is visible:

1. Reduce topic breadth or message volume for the stanza.
2. Spread load across more input stanzas or forwarders if operationally acceptable.
3. Check Splunk host CPU and I/O pressure before assuming the broker is the bottleneck.

## Input fails with insecure TLS disabled

Since v2.3.0, the following options are **blocked by default** in production:

- MQTT broker `skip_verify=1` (in `ta_mqtt_mqtt_broker.conf`)
- Input `hec_verify_tls=0` (in the subscription stanza)
- Input `hec_endpoint` using plain `http://`

`allow_insecure_tls = 1` also makes the add-on's local splunkd REST calls skip
certificate verification (see
[Input fails with splunkd certificate verification error](#input-fails-with-splunkd-certificate-verification-error)).
While it is enabled, every input logs a warning at start
(`allow_insecure_tls=1 is active ...`).

Before enabling it for HEC, prefer a CA file: if the HEC certificate is signed by
Splunk's default CA, keep `hec_verify_tls=1`. `$SPLUNK_HOME/etc/auth/cacert.pem` is
trusted automatically when present, or set `hec_ca_file` on the input to the
absolute path of the PEM CA bundle that signed the HEC certificate.

To use the insecure options in a **dev/lab** environment only, enable the global override:

```ini
# $SPLUNK_HOME/etc/apps/TA-MQTT/local/ta_mqtt_settings.conf
[security]
allow_insecure_tls = 1
```

Or set **Allow insecure TLS (dev/lab)** under Configuration → Security (advanced)
when that tab is exposed in the UI.

After changing this file, restart the affected MQTT inputs or restart Splunk.
Leave `allow_insecure_tls = 0` (default) in production.

Typical log error when the gate blocks startup:

```text
ValueError: HEC TLS verification disabled is disabled by default. Set allow_insecure_tls=1 ...
```

## Input refuses to send credentials without TLS

Log error:

```text
Broker '<name>' (<host>:<port>): Refusing to send MQTT username/password over a plaintext (non-TLS) connection. ...
```

The broker connection has a `username` but `use_tls` is off. Fix in production:
enable **Enable TLS/SSL** on the broker (typically port `8883`) and configure
`ca_cert` if needed. For a dev/lab broker only, allow plaintext credentials:

```ini
# $SPLUNK_HOME/etc/apps/TA-MQTT/local/ta_mqtt_settings.conf
[security]
allow_plaintext_credentials = 1
```

Or enable **Allow plaintext MQTT credentials (dev/lab)** under Configuration →
Security (advanced). The input then logs a `... are sent in PLAINTEXT ...` warning
at every start. Anonymous brokers (empty `username`) are not affected.

## Input fails with missing encrypted credentials

Log errors such as:

```text
Cannot load broker configuration: Encrypted credentials for broker '<name>' could not be read from Splunk credential storage. ...
Cannot load broker configuration: Broker '<name>' field 'password' is still masked after decryption. ...
```

The broker stanza holds the `******` mask but the matching entry in Splunk
credential storage (`passwords.conf`, realm
`__REST_CREDENTIAL__#TA-MQTT#configs/conf-ta_mqtt_mqtt_broker`) is missing or
unreadable, for example after copying `local/ta_mqtt_mqtt_broker.conf` between
instances without `passwords.conf`. The input refuses to authenticate with the
mask. Re-enter the password and/or client private key on
`Configuration → Broker Connections` and save.

## Input fails with splunkd certificate verification error

The add-on calls the local splunkd management API (`https://localhost:<SPLUNK_MGMT_PORT>`,
default `8089`) to provision HEC tokens. When `$SPLUNK_HOME/etc/auth/cacert.pem`
exists, the splunkd certificate chain is verified against it (the host name is not
checked, since the target is always `localhost`). Typical symptoms:

```text
Unable to provision a valid HEC token: <urlopen error [SSL: CERTIFICATE_VERIFY_FAILED] ...>
```

This happens when splunkd uses a certificate signed by a CA other than
`cacert.pem`. Options:

1. Add the CA that signed the splunkd certificate to `$SPLUNK_HOME/etc/auth/cacert.pem`.
2. Dev/lab only: set `allow_insecure_tls = 1`, which restores unverified local
   splunkd calls (and logs a warning at every input start).

## Input fails with broker not found

If the log shows an error similar to `Broker '<name>' not found in ta_mqtt_mqtt_broker.conf`,
the input stanza references a broker name that does not exist in the broker
configuration set.

Verify that:

1. The broker was created on `Configuration > MQTT Brokers`.
2. The input's `broker` field matches the broker stanza name exactly.
3. Local Docker test config under `.splunk-persist/TA-MQTT-local/` is consistent if you are bind-mounting local configs.

## Local Docker broker does not accept connections

The local Compose stack uses Mosquitto with configuration mounted from
`tools/mosquitto.conf`.

Check service state with:

```bash
docker compose ps
docker compose logs --tail 50 mosquitto
```

The expected local endpoint is `localhost:1883`.

## Duplicate fields like `field` and `field_`

This usually indicates overlapping extraction methods. TA-MQTT now uses a single
search-time path for payload extraction. Confirm active props:

```bash
docker exec -u splunk splunk /opt/splunk/bin/splunk btool props list mqtt:message --debug
```

If duplicates remain, run a fresh search window (`earliest=-15m`) to avoid stale
field discovery from old events.

## Configuration page shows "Unknown error"

This often appears when the UCC Configuration table cannot render a column. Boolean
fields such as `use_tls` must use a `mapping` in the table `header`, for example:

```json
{
  "field": "use_tls",
  "label": "TLS",
  "mapping": {
    "0": "No",
    "1": "Yes",
    "false": "No",
    "true": "Yes",
    "[[default]]": "No"
  }
}
```

After changing `globalConfig.json`, rebuild with `ucc-gen build ... --overwrite` and
restart Splunk.

Check Splunk internal logs for the root cause:

```spl
index=_internal source=*splunkd* (component=PersistentScript OR component=ExecProcessor)
  (TA_MQTT OR TA-MQTT) (ERROR OR stderr)
```

## Monitoring dashboard shows unknown error or duplicate time pickers

The UCC-generated Monitoring dashboard is post-processed by `additional_packaging()`
in `additional_packaging.py` (invoked after `cleanup_output_files()` during
`ucc-gen build`).
to use a single global time token (`global_time`) and 60s auto-refresh.

After changing dashboard packaging logic:

1. `docker compose stop splunk`
2. `rm -rf output/TA-MQTT` (use Docker if `local/` is root-owned: `docker run --rm -v "$(pwd)/output:/output" alpine rm -rf /output/TA-MQTT`)
3. Rebuild with `--ta-version` matching `package/app.manifest`
4. `docker compose up -d splunk`

Expected UI:

- One **Time** picker at the top of the Monitoring dashboard
- All tabs (Overview, Data ingestion, Errors, Resource) follow `form.global_time.*` in the URL

Do not patch minified `Dashboard.*.js` bundles by hand; invalid ES module edits cause a blank dashboard with an unknown error.

## Search navigation page is empty

The **Search** item uses a classic Splunk dashboard view (`package/default/data/ui/views/search.xml`), not the UCC React shell. Rebuild and restart Splunk if the view was added or updated recently.

## Quick runtime checks

```bash
docker exec -u splunk splunk /opt/splunk/bin/splunk btool props list mqtt:message --debug
```
