# Docker Observability Stack

**Assembly and integration by Maksym Pobihailenko.** Modular observability for Linux and Docker: Prometheus for metrics, Loki for logs, and Grafana for exploration and dashboards.

The `monitoring-stack` project contains the central Compose deployment and a remote collector template in `collector/`. Do not run the template on the central host. For each remote Linux host, the packaging script builds a ZIP with its own configuration and TLS key. This is a fresh deployment package, not a migration of existing data. [Editable architecture diagram](architecture.drawio).

![Architecture: operator, remote collectors, mTLS receiver, and storage](architecture.png)

## Architecture

- **`storage/`**: `prometheus` stores metrics and `loki` stores logs. Their ports, `9090` and `3100`, are not published. **`web/`**: `nginx` accepts HTTPS and proxies to `grafana:3000`. Grafana provisions the data sources and dashboards automatically.
- **`collectors/`**: the central `alloy` collects Linux metrics and Docker and journald logs. `docker-exporter` obtains Docker metrics through `docker-api-proxy` on the isolated Docker API network. Alloy writes to Prometheus and Loki over the internal `telemetry` network.
- **`receiver/`** (Compose profile `receiver`): `telemetry-ingress` listens for HTTPS/mTLS on a private or VPN address, with host port `9443` mapping to container port `8443/tcp` by default. Only `POST /api/v1/write` → `prometheus:9090` and `POST /loki/api/v1/push` → `loki:3100` are accepted, and only from the allowed CIDR. Grafana uses a separate listener.
- The remote package runs `alloy`, `docker-exporter`, and `docker-api-proxy` without publishing ports. The collector initiates the connection. `instance` and `monitoring_stack` are labels, not access controls: the certificate does not bind submitted labels to the collector's identity.

**Why this layout?** Local monitoring works without the `receiver` profile. Remote ingestion can be enabled independently, and collectors can be added from the single `collector/` template. Separating `frontend`, `telemetry`, `ingest-edge`, and `docker-api` keeps storage and the Docker API internal and separates Grafana access from telemetry writes. The [draw.io diagram](architecture.drawio) has two pages: telemetry flows, and trust boundaries and component ownership.

## 1. Prepare the central host

Requirements: Linux with systemd/journald, rootful Docker Engine, Docker Compose v2.20+ (`include` support), Bash, Python 3.10+, OpenSSL 3.0+ for the PoC PKI, and access to the container registries. Collectors need a network route to the receiver and DNS resolution if you use a hostname. Docker API access goes through a proxy that allows only selected read operations. Read-only mounts of `/proc`, `/sys`, the host root filesystem, and journal directories support host metrics and logs. Run this setup on trusted Linux hosts. Use a non-root operator account with Docker access to configure the stack and issue certificates. Keep `pki/`, `secrets/`, and `tls/` private (mode `0700`). Do not mount the raw Docker socket into additional containers.

From the central project directory:

```bash
cp -n .env.example .env
stat -c %g /run/docker.sock
```

Configure `.env`:

- `COMPOSE_PROJECT_NAME`: choose the Compose project name before deployment; changing it later changes the names of the volumes Compose uses.
- `MONITORING_STACK_ID`: identifies this stack in telemetry queries. Use the same value on its collectors. `TELEMETRY_INSTANCE`: a unique name for the central host. `DOCKER_SOCKET_GID`: the GID returned by `stat`.
- `GRAFANA_HOST`: the DNS name or IP clients use, without a scheme or port. It must appear in the certificate SAN. `GRAFANA_BIND_IP`: use `127.0.0.1` for central-host-only access, or a specific private/VPN address. `GRAFANA_PORT`: the port on the host. `GRAFANA_URL`: the full HTTPS URL, including the port if it is not `443`. Restrict non-loopback access with a firewall; do not expose it to the WAN.
- `INGEST_HOST`: the receiver's DNS name or IPv4 address, without a scheme or port. The PKI script uses it as the SAN. For remote collection, set `INGEST_BIND_IP` to the central host's private or VPN IP and `INGEST_PORT` to the host port. Set `INGEST_ALLOWED_CIDR` to the collector IP with `/32` or to the actual collector subnet as seen by NGINX. For multiple separate subnets, add separate `allow` directives to `receiver/nginx.conf.template` rather than allowing all sources.

Create the initial Grafana password only if the file does not already exist. The directory is private; the file is mounted separately and made readable by the Grafana container's UID:

```bash
install -d -m 0700 secrets
(umask 077; set -o noclobber; openssl rand -hex 24 > secrets/grafana-admin-password) && chmod 0444 secrets/grafana-admin-password
```

## 2. Issue PoC certificates on the central host

After configuring `.env`, run this **from the central project directory**:

```bash
python3 scripts/pki.py
```

The script creates a root CA (`pki/ca/ca.crt` and `pki/ca/ca.key`) and issues both server certificates without password prompts or CSR files. It installs the Grafana pair as `secrets/grafana.crt` and `secrets/grafana.key`, and the receiver pair as `receiver/tls/server.crt` and `receiver/tls/server.key`. It copies the public root to `receiver/tls/clients-ca.crt` to verify collector certificates. Running the script again does not overwrite existing files. Set `GRAFANA_HOST` and `INGEST_HOST` to the names or IPs clients actually use.

**For PoC and testing only:** the root key is unencrypted. It is not mounted into containers or included in collector ZIPs. X.509 requires `notAfter`; the script uses OpenSSL's `-days` option to set expiration near the end of the year 9999, with leaf certificates expiring before the root. Some client policies may reject such long-lived certificates. The scripts do not manage revocation. If a key is compromised, block the affected host promptly and replace the relevant trust material. Do not disable TLS verification. For `curl`, use the public `pki/ca/ca.crt` as the trust anchor.

> **For production**, skip the PoC PKI script and do not distribute keys via PoC ZIPs. Use a managed CA with bounded certificate lifetimes, rotation, and revocation. For Grafana, install the `serverAuth` certificate with its Grafana SAN and full chain at `secrets/grafana.crt`, and its key at `secrets/grafana.key`. For the receiver, install the `serverAuth` certificate with the receiver SAN and full chain at `receiver/tls/server.crt`, and its key at `receiver/tls/server.key`. Put the public CA trust bundle used to verify clients at `receiver/tls/clients-ca.crt`. Issue each collector a separate `clientAuth` certificate, preferably with a key generated on that collector. Deploy the `collector/` template and copy its `.env.example` to `.env`. Put the client's certificate chain at `tls/agent.crt`, its key at `tls/agent.key`, and the CA used to verify the receiver at `tls/server-ca.crt`. Prefer a dedicated collector CA for client verification rather than trusting the entire corporate root.

## 3. Start the central stack

```bash
docker compose config --quiet
docker compose up -d --wait
# To enable remote ingestion:
docker compose --profile receiver config --quiet
docker compose --profile receiver up -d --wait
docker compose exec -T telemetry-ingress nginx -t  # Only if the receiver is running
docker compose ps
```

Open `GRAFANA_URL` and sign in as `admin`. The initial password is in `secrets/grafana-admin-password`. To verify a loopback deployment when the hostname does not resolve locally:

```bash
curl --resolve monitoring.example.net:8443:127.0.0.1 \
  --cacert pki/ca/ca.crt https://monitoring.example.net:8443/api/health
```

### Grafana dashboards

Open **Dashboards → Monitoring**. The dashboards are provisioned from [`web/grafana/dashboards/`](web/grafana/dashboards/); make persistent edits in those JSON files rather than the Grafana UI.

- [Docker & Host Overview](web/grafana/dashboards/docker-containers.json): host CPU, RAM, and root filesystem headroom; per-container CPU, RAM, network, block I/O, PIDs and state, plus Docker stdout/stderr. Container CPU is in logical cores; Docker API memory is raw usage, not working set.
- [Linux Host Diagnostics](web/grafana/dashboards/linux-host.json): CPU modes and load, PSI, processes, RAM/swap, filesystem and inode usage, disk latency and throughput, and network throughput/errors. Filter the diagnostics by host, mount, disk or network interface. **Filesystem capacity by mount** combines mount point, backing device or logical volume, filesystem type, read/write mode, filesystem capacity, used and available bytes, and a colored fill bar that grows as available space falls (green below 80%, amber from 80%, red from 90%). `Used` subtracts all free blocks; `Available` excludes reserved space, so those columns need not add up to `Capacity`. The bar shows `100% − available %`, including reservations. PSI requires kernel support; idle disks have no latency sample.
- [Linux System Journal](web/grafana/dashboards/linux-journal.json): counts by severity and busiest systemd units, with filters for host, unit, priority and literal text. Expand an entry to see its labels. Select **All** units to include entries without a unit label.
- [Monitoring Health](web/grafana/dashboards/monitoring-health.json): scrape targets and Docker exporter errors.

For example, choose **Host** and **Container** in Docker & Host Overview, then enter a known message fragment into **Log contains** and confirm with Enter. The filter is case-sensitive and affects only logs and log volume, not performance metrics. A container may serve metrics without producing stdout/stderr in the selected time range; the collector also intentionally excludes some internal services to avoid log feedback loops. Use the dashboard links to carry the selected host and time range into Linux diagnostics or the system journal.

In Linux Host Diagnostics, **Top Processes** shows the top 10 active process groups by CPU (100% = one logical CPU; two-minute rate) and RSS, with historical charts. Alloy reads the existing read-only `/host/proc` mount every 30 seconds without extra capabilities or published ports. Names come from Linux `comm` (usually up to 15 visible characters); identical names are grouped across the host, including containers. Kernel threads, inaccessible or short-lived processes can be missing. Group RSS can count shared pages more than once; these are not unique physical-memory totals. PID, command-line arguments, thread names and `smaps` are not exported.

Existing remote collectors do not update automatically. To enable their process panels, copy the updated [`collector/config.alloy`](collector/config.alloy) to the remote collector's existing directory as `config.alloy` (retain its `.env`, certificates and volumes), then run `docker compose run --rm --no-deps alloy validate /etc/alloy/config.alloy` and `docker compose up -d --no-deps --force-recreate alloy` there. In Grafana Explore, verify `up{job="node-processes",instance="collector-01"}` and `namedprocess_namegroup_memory_bytes{job="node-processes",instance="collector-01",memtype="resident"}`, substituting that collector's instance. CPU rates appear after multiple scrapes.

## 4. Build a ZIP and deploy a remote collector

### On the central host: build the package

```bash
cp -n collector.env.example collector.env
```

Set the following in `collector.env`:

```dotenv
TELEMETRY_INSTANCE=collector-01
TELEMETRY_SERVER=ingest.example.net:9443
```

`TELEMETRY_INSTANCE` is a unique host name using lowercase ASCII letters, digits, and hyphens. It must not start or end with a hyphen. `TELEMETRY_SERVER` is the **receiver's** DNS name or IPv4 address and port, without `https://` or a path. The script verifies that the host matches the SAN in `receiver/tls/server.crt` before issuing the collector certificate. It reads `MONITORING_STACK_ID` from the central `.env`.

```bash
python3 scripts/package-collector.py
# Or use a separate configuration file for a particular host:
# python3 scripts/package-collector.py collector-01.env
```

The script creates `packages/collector-01.zip` from `collector/`, with a ready-to-use `.env`, the client certificate and key (`tls/agent.crt` and `tls/agent.key`), and the public `tls/server-ca.crt`. The name is reserved in `pki/endpoints/`; trying to generate the same name again fails **even after the ZIP has been moved**. Choose a new name for each additional host. The receiver does not need to restart if the new source is already allowed by `INGEST_ALLOWED_CIDR`.

**The ZIP contains the collector's private key.** Transfer it over SCP/SFTP or another approved secure channel. Do not send it via Slack, email, or Git. Keep `packages/` private and delete unneeded ZIP copies after transfer or protect them as secrets. The ZIP does not contain the CA private key or either server private key.

### On the remote host: set two GIDs and start the collector

Extract the ZIP into a **new** private directory. The example does not require `unzip`:

```bash
mkdir -m 0700 collector-01
(umask 022; python3 -m zipfile -e collector-01.zip collector-01)
cd collector-01
chmod 0700 tls
chmod 0600 .env
chmod 0440 tls/agent.key
stat -c '%n %g' /run/docker.sock tls/agent.key
```

In the generated `.env`, set **only `DOCKER_SOCKET_GID` and `TELEMETRY_TLS_GID`** to the values from `stat`. Only trusted users should belong to the key's group. Keep the generated instance name and receiver address when deploying this host's package.

```bash
docker compose config --quiet
docker compose run --rm --no-deps alloy validate /etc/alloy/config.alloy
docker compose up -d --wait
docker compose logs --tail=100 alloy
```

## 5. Verify and maintain the deployment

In Grafana Explore, select Prometheus and run the following queries. Replace `collector-01` with `central-01` to check local collection:

```promql
node_memory_MemTotal_bytes{monitoring_stack="monitoring",instance="collector-01"}
docker_container_state{monitoring_stack="monitoring",instance="collector-01",state="running"}
```

On the collector, run `logger -t monitoring-test monitoring-collector-ok`. In Explore, select Loki and run:

```logql
{monitoring_stack="monitoring",instance="collector-01",job="journal"} |= "monitoring-collector-ok"
{monitoring_stack="monitoring",instance="collector-01",job="docker"}
```

Group Docker metrics by `instance` and `name`, because container names can repeat across hosts. In a dashboard, select the relevant `instance` and check the time range. To troubleshoot, run `docker compose ps`, `docker compose logs --tail=100 alloy` on the collector, and `docker compose --profile receiver logs --tail=100 telemetry-ingress` on the central host. To stop without deleting volumes, run `docker compose stop` on the collector and `docker compose --profile receiver stop` on the central host.

**Data and backups.** Central named volumes: `grafana_data`, `prometheus_data` (target retention: 30 days, TSDB limit `20GB`), `loki_data` (14 days), and `alloy_data` (WAL and read positions). The collector has its own `alloy_data` volume. For a consistent backup, stop the stack and snapshot each volume using your storage tooling or archive the volume with a read-only mount. Preserve ownership and permissions. Keep separate encrypted backups of `.env`, `pki/` (including `pki/endpoints/`), `secrets/`, and `receiver/tls/`. If you retain generated ZIPs, protect their backups like private keys. To restore, stop the stack, use the same `COMPOSE_PROJECT_NAME`, and restore the files and corresponding volumes. Start the services and repeat the Grafana Explore checks. Test restoration in a separate Compose project first. Do not use `down -v` for a routine shutdown.

## Licensing and component provenance

The source files in this assembly are licensed under **[Apache-2.0](LICENSE)**. This permissive license allows use, modification, and redistribution, including commercial use, subject to its terms. It also preserves the Apache-2.0 terms of the adapted [grafana/alloy-scenarios](https://github.com/grafana/alloy-scenarios/tree/main/docker-monitoring) examples. See [NOTICE](NOTICE) and the modification headers in both `config.alloy` files. When redistributing these files, retain the license, applicable attributions, and modification notices.

Compose **references** separate container images. Neither the source archive nor the collector ZIP contains those images. This assembly does not change upstream licenses or trademarks. The main upstream licenses for the pinned versions are:

- **Grafana Labs:** [Grafana 13.3.2 — AGPL-3.0-only by default, with file-level exceptions](https://github.com/grafana/grafana/blob/v13.3.2/LICENSING.md); [Loki 3.7.11 — AGPL-3.0](https://github.com/grafana/loki/blob/v3.7.11/LICENSE); [Alloy 1.22.0 — Apache-2.0](https://github.com/grafana/alloy/blob/v1.22.0/LICENSE).
- **Prometheus project (CNCF):** [Prometheus 3.16.0 — Apache-2.0](https://github.com/prometheus/prometheus/blob/v3.16.0/LICENSE).
- **davidborzek:** [Docker Exporter 0.7.0 — MIT](https://github.com/davidborzek/docker-exporter/blob/v0.7.0/LICENSE).
- **NGINX project:** [NGINX 1.31.10 — BSD-2-Clause](https://github.com/nginx/nginx/blob/release-1.31.10/LICENSE).
- **HAProxy project:** [HAProxy — GPLv2 core, certain LGPL headers, and an OpenSSL exception](https://github.com/haproxy/haproxy/blob/master/LICENSE). See `LICENSE` and `doc/` in the [3.2.28 source archive](https://www.haproxy.org/download/3.2/src/haproxy-3.2.28.tar.gz).

This is not an inventory of every library in the images. If you build, modify, or redistribute the images themselves, review the terms for those images and their dependencies separately.
