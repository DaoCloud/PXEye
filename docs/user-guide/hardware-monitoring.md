---
page_id: hardware-monitoring
language: en
title: Hardware monitoring
description: Configure power shelf and switch BMC monitoring endpoints and credentials, apply them to NICo hardware-health, and connect Prometheus and Grafana.
navigation_group: configuration
updated_at: "2026-12-17"
product_version: "0.22.16"
---

# Hardware monitoring

**English** · [简体中文](hardware-monitoring.zh-CN.md) · [Page guides](README.md)

## 1. Enable monitoring in Managed devices

In **Device management → Managed devices**, select one or more power shelves or NVSwitch devices and choose **Hardware monitoring → Enable monitoring**. Registration and import only save inventory. This workflow excludes compute servers and DPUs.

## 2. Check device details

Monitoring reuses the controller address and credentials over HTTPS on port 443. Each device needs a serial number and a unique controller MAC. Rack is optional. For a registered device, use **Address management** to fill in missing values or choose **Read device information** for a read-only lookup. If multiple MACs are returned, choose the controller management interface. After saving edits, select devices marked **Pending sync** and confirm synchronization.

## 3. Apply and diagnose

1. Review additions, updates or removals. Unselected devices stay monitored. Correct any blocking issues and preview again.
2. The first activation switches collection to PXEye-managed static endpoints and disables NICo API discovery, health reporting, log collection and leak detection. Cancel if other workloads depend on them. Changes can briefly interrupt collection during a rolling restart of the collector. Devices are not restarted.
3. In **Configuration → Hardware monitoring**, select a count to filter the table. Open details for sample and failure counts. Applying configuration does not verify collection. For failures, check credentials and management connectivity. For unknown status, check service readiness and metric endpoints.
4. Disable monitoring from Managed devices. Disabling the last device restores the previous collector configuration. **Deployment history** can restore an earlier device list without restoring old passwords. For legacy unlinked endpoints, history also offers a full return to the original configuration.

PXEye reads the collector directly. Copy the cluster-internal address from **Hardware monitoring → Monitoring settings** and configure Prometheus separately. Enabling monitoring creates no Service or ServiceMonitor.

### Reading endpoint status

The page groups devices by pending, normal, failed and unknown collection. Select a count to isolate a group and select it again to return to all groups. Each strip covers 15 minutes in 30-second slots. Hover for timestamps or open Details for a list of checks.

- Failed means no usable data after collection or newly observed sensor read failures. Cumulative failures also include earlier issues.
- Unknown means the collector, configuration or data could not be verified, or no sensor iteration advance was seen for three minutes. Check the configured interval if collection is slow.
- Pending means waiting for the first or next iteration, even if older samples exist.
- Normal means PXEye observed an advancing sensor iteration with sensors and samples and no newly observed sensor read failures. This does not certify hardware health.

In **Hardware monitoring → Monitoring settings → Status checks**, choose a different interval and select **Save**. PXEye checks enabled endpoints every five minutes by default, even with the page closed. This does not change NICo’s BMC collection interval. Recent observations are held in memory and reset on PXEye restart.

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

Download the dashboard JSON from **Hardware monitoring → Monitoring settings** (power shelf and switch BMC, each in English and Chinese). In Grafana choose **Dashboards → New → Import**, upload the file and select your Prometheus data source when asked. Dashboard filters use the `rack_id` and `endpoint_ip` labels.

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
