---
page_id: hardware-monitoring
language: en
title: Hardware monitoring
description: Configure power shelf and switch BMC monitoring endpoints and credentials, apply them to NICo hardware-health, and connect Prometheus and Grafana.
navigation_group: configuration
updated_at: "2026-12-16"
product_version: "0.22.16"
---

# Hardware monitoring

**English** · [简体中文](hardware-monitoring.zh-CN.md) · [Page guides](README.md)

## 1. Purpose and entry point

Open **Configuration → Hardware monitoring (配置 → 硬件监控)** to configure the monitoring endpoints and credentials of power shelves and switch BMCs in PXEye. PXEye applies them to the already deployed NICo hardware-health service. hardware-health collects Redfish data and exposes Prometheus metrics at `/telemetry`. The page shows the collection status of every endpoint. It does not change the NICo installation itself: only the hardware-health configuration and the credential Secret are written.

## 2. Field values

**Endpoint**

| Field | Meaning |
|---|---|
| Type | Power shelf, or switch BMC. |
| IP | BMC address used for collection. |
| Port | BMC HTTPS port. Defaults to 443. |
| MAC | BMC MAC address. Required and unique across all endpoints; it identifies the endpoint in metrics. |
| SN | Serial number, used as a label for identification. |
| Rack | Rack identifier, exposed as the `rack_id` label and used by dashboard filters. |
| Credential profile | The profile that supplies the BMC user name and password. |

**Credential profile**

| Field | Meaning |
|---|---|
| Name | Profile name referenced by endpoints. |
| User name | BMC account used for collection. |
| Password | Write-only: it is never shown again. It is stored in a cluster Secret and is not saved locally by PXEye. Leave it empty on edit to keep the stored value. |

## 3. Actions

1. **Save draft** stores the endpoints and profiles in PXEye without touching the cluster.
2. **Preview changes** shows the difference between the draft and what is currently applied.
3. **Apply** writes the configuration to hardware-health. Applying performs a rolling restart of the health Pod, so collection is briefly interrupted. Applying also switches off hardware-health's NICo API endpoint source and its health reporting, so that only the endpoints on this page are collected. Both are restored when monitoring is disabled.
4. **Update credentials**: a changed password takes effect in about 60 seconds without a restart.
5. **Collection status** is shown per endpoint:
   - **Collecting (采集正常)**: the latest round succeeded.
   - **Collection failed (采集失败)**: the latest round failed; check reachability, port, credentials and the BMC itself.
   - **Waiting for first round (等待首轮采集)**: applied, no round has finished yet.
   - **Unknown (未知)**: the status cannot be read, for example because hardware-health is unreachable.
6. **Drift notice**: if something outside PXEye, such as `helm upgrade`, overwrote the configuration, the page warns that it differs from the last applied version. Apply again to restore it.
7. **History and rollback** lists previous applied versions; choose one to roll back and apply it.
8. **Disable monitoring** restores the original hardware-health configuration, including the NICo API endpoint source and health reporting that applying had switched off.

## 4. Connect Prometheus

Scrape `http://<health-service>.<namespace>.svc:9009/telemetry`. In a default deployment the namespace is `nico-system` and the Service is `nico-nico-hardware-health`. hardware-health also serves service-level metrics (`active_endpoints`, `discovery_endpoints`, `collector_fetch_failures_total`) on `/metrics`; add a second endpoint if you want them.

ServiceMonitor (replace the selector labels with the labels actually present on the Service):

```yaml
apiVersion: monitoring.coreos.com/v1
kind: ServiceMonitor
metadata:
  name: pxeye-hardware-health
  namespace: nico-system
spec:
  selector:
    matchLabels:
      <label-key>: <label-value>   # copy from: kubectl -n nico-system get svc nico-nico-hardware-health --show-labels
  namespaceSelector:
    matchNames: [nico-system]
  endpoints:
    - port: <metrics-port-name>    # the Service port named for 9009
      path: /telemetry
      interval: 30s
```

Plain `scrape_config`:

```yaml
scrape_configs:
  - job_name: pxeye-hardware-health
    metrics_path: /telemetry
    scrape_interval: 30s
    static_configs:
      - targets: ["nico-nico-hardware-health.nico-system.svc:9009"]
```

## 5. Grafana dashboards

Download the dashboard JSON from the page (power shelf and switch BMC, each in English and Chinese). In Grafana choose **Dashboards → New → Import**, upload the file and select your Prometheus data source when asked. Dashboard filters use the `rack_id` and `endpoint_ip` labels.

## 6. Metric dictionary

All hardware metrics are gauges named `carbide_hardware_health_<family>`. Status metrics always have the value 1 and carry the state in labels (for example `chassis_health="ok"`), so filter on the label, not the value. Common labels: `endpoint_key`, `endpoint_mac`, `endpoint_ip`, `rack_id`, `serial_number`, `collector_type`.

| Metric family | Applies to | Meaning |
|---|---|---|
| `hw_powersupply_capacity_watts` | Power shelf | Rated capacity of each power supply. |
| `hw_powersupply_status_state` | Power shelf | Power supply state and health in labels. |
| `hw_chassis_status_state` | Power shelf | Chassis state, health and power state in labels. |
| `hw_power_subsystem_status_state` | Power shelf | Power subsystem state and health in labels. |
| `hw_manager_status_state` | Power shelf | Management controller state and firmware version in labels. |
| `hw_sensor_power_watts` | Both | Power readings (power shelf: total and per-supply input and output; switch BMC: per-chip power). |
| `hw_sensor_voltage_volts`, `hw_sensor_current_amperes` | Power shelf | Voltage and current readings; `sensor_name` identifies the measuring point. |
| `hw_sensor_temperature_celsius` | Both | Temperature readings. |
| `hw_sensor_rotational_rpm` | Power shelf | Fan speed. |
| `active_endpoints` | Service | Endpoints currently collected. |
| `discovery_endpoints` | Service | Endpoints per discovery stage. |
| `collector_fetch_failures_total` | Service | Counter of failed collections; alert on `increase(...) > 0`. |

Sensor ranges (`reading_range`) are device ranges, not alert thresholds. A missing hardware metric should first be checked against the service-level metrics: it may be a collection failure rather than a hardware fault.

## 7. Example

All values are fictional. Create a credential profile `bmc-readonly` with user `monitor`. Add the endpoint:

| Field | Value |
|---|---|
| Type | Power shelf |
| IP / Port | 192.0.2.10 / 443 |
| MAC | 02:00:00:00:00:01 |
| SN | PS-EXAMPLE-01 |
| Rack | rack-a |
| Credential profile | bmc-readonly |

Save the draft, preview, apply, and wait until the endpoint changes from "Waiting for first round" to "Collecting". Then import the power shelf dashboard in Grafana.

## 8. Notes

- Applying restarts the health Pod; schedule it outside periods where continuous data is required.
- MAC must be unique; a duplicate blocks saving.
- Passwords are never displayed or exported. Re-enter them if the Secret is lost.
- Disabling monitoring restores the original configuration; endpoints configured here stop being collected.
- Keep production addresses, serial numbers and credentials out of documents and tickets that leave the site.
