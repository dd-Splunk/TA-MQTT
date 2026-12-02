# Security Policy

## Supported Versions

| Version | Supported |
| ------- | --------- |
| 2.4.x   | Yes       |
| 2.3.x   | No        |
| 2.2.x   | No        |
| < 2.2   | No        |

Security fixes are delivered in patch or minor releases on the `main` branch and published as tagged stable releases (`v*`).

## Reporting a Vulnerability

**Please do not open public GitHub issues for security vulnerabilities.**

Report security issues privately using one of the following channels:

1. **GitHub Security Advisories (preferred):**  
   https://github.com/dd-Splunk/TA-MQTT/security/advisories/new

2. **Email:**  
   dodessy@cisco.com  
   Subject: `[TA-MQTT Security]`

Include:

- Affected version(s)
- Steps to reproduce
- Impact assessment (confidentiality, integrity, availability)
- Proof of concept, if available

### What to Expect

| Stage | Target timeline |
| ----- | ---------------- |
| Acknowledgement | 2 business days |
| Initial triage | 5 business days |
| Fix or mitigation plan | 15 business days (severity-dependent) |
| Coordinated disclosure | After fix is available on `main` and in a stable release |

We may request additional information and will keep reporters informed of status.

## Scope

In scope:

- `package/` add-on source code shipped in releases
- GitHub Actions workflows and release artifacts (`.spl`)
- Credential handling (MQTT passwords, TLS keys, HEC tokens)
- TLS/mTLS configuration paths

Out of scope:

- Splunk platform vulnerabilities (report to Splunk)
- Third-party MQTT broker misconfiguration
- Local development compose stacks unless they introduce a defect in the add-on itself

## Secure Usage Notes

- Do not enable `skip_verify`, disable HEC TLS verification, or use an `http://` HEC endpoint in production. These require `allow_insecure_tls=1` under **Configuration → Security (advanced)**, which is for dev/lab only and logs a warning at every input start; it also disables verification of local splunkd calls.
- Enable TLS on broker connections that use a username/password. Credentials over plain TCP are refused unless `allow_plaintext_credentials=1` is set (dev/lab only).
- Keep `hec_verify_tls=1`. For Splunk's default certificates, `$SPLUNK_HOME/etc/auth/cacert.pem` is trusted automatically; otherwise set `hec_ca_file` to the CA bundle that signed the HEC certificate.
- Use specific topic filters; subscribe to `#` only on trusted brokers. Payloads larger than 1 MiB are dropped.
- Store broker credentials and client private keys in Splunk credential storage; never commit them to source control. The add-on stores broker passwords, client private keys and per-input HEC tokens encrypted, and only `admin` / `sc_admin` can read inputs and stored credentials of this app.
- Install add-ons only from official [GitHub Releases](https://github.com/dd-Splunk/TA-MQTT/releases) and verify the published `TA-MQTT-x.y.z.spl.sha256` checksum file.

## Security Hardening in This Repository

- AppInspect validation blocks failing builds in CI
- Gitleaks secret scanning on pull requests
- Dependabot monitoring for Python and GitHub Actions dependencies
- GitHub Actions pinned to immutable commit SHAs
- App permissions (`package/metadata/default.meta`): write limited to `admin` / `sc_admin`; inputs and `passwords` readable by `admin` / `sc_admin` only
- HEC token stored encrypted (UCC credential storage) and not shown in the UI; the input does not write it back to `inputs.conf`
- HEC endpoint validation (https only, no embedded credentials or non-HTTP schemes), redirects refused, and HEC error logs without response bodies
- mTLS client key temp files deleted immediately after loading
- Bounded MQTT ingestion: 1 MiB payload limit, item and byte-bounded queue, validated topic segments for CIM fields
- Local splunkd REST calls verified against `$SPLUNK_HOME/etc/auth/cacert.pem` when present
- Unit tests for these controls in `tests/test_mqtt_subscriber_security.py` (`python3 -m unittest discover -s tests`)
- Local Compose stack publishes ports on `127.0.0.1` only
