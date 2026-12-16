---
page_id: hardware-monitoring
language: zh-CN
title: 硬件监控
description: 配置电源框和交换机 BMC 的监控端点与凭据，下发到 NICo hardware-health，并对接 Prometheus 与 Grafana。
navigation_group: configuration
updated_at: "2026-12-16"
product_version: "0.22.16"
---

# 硬件监控

[English](hardware-monitoring.md) · **简体中文** · [页面使用指南](README.zh-CN.md)

## 1. 用途与入口

进入 **配置 → 硬件监控**，在 PXEye 中配置电源框和交换机 BMC 的监控端点与凭据。PXEye 把配置下发到已部署的 NICo hardware-health，由其采集 Redfish 数据并通过 `/telemetry` 暴露 Prometheus 指标。页面会回显每个端点的采集状态。本页不改变 NICo 安装，只写入 hardware-health 配置和凭据 Secret。

## 2. 字段填写

**端点**

| 字段 | 含义 |
|---|---|
| 类型 | 电源框，或交换机 BMC。 |
| IP | 采集使用的 BMC 地址。 |
| 端口 | BMC HTTPS 端口，默认 443。 |
| MAC | BMC MAC 地址。必填且在所有端点中唯一，用于在指标中标识端点。 |
| SN | 序列号，作为标签用于识别。 |
| 机柜 | 机柜标识，输出为 `rack_id` 标签，看板按它过滤。 |
| 凭据 profile | 提供 BMC 用户名和密码的凭据方案。 |

**凭据 profile**

| 字段 | 含义 |
|---|---|
| 名称 | 端点引用的 profile 名称。 |
| 用户名 | 采集使用的 BMC 账号。 |
| 密码 | 只写不回显，保存在集群 Secret 中，不落 PXEye 本地。编辑时留空表示保留已存值。 |

## 3. 操作步骤

1. **保存草稿**：只在 PXEye 中保存端点和 profile，不触碰集群。
2. **预览变更**：显示草稿与当前已下发配置的差异。
3. **下发**：把配置写入 hardware-health。下发会滚动重启 health Pod，采集会短暂中断。下发还会关闭 hardware-health 的 NICo API 端点来源及健康上报，使其只采集本页的端点；停用监控后恢复。
4. **更新凭据**：修改密码后约 60 秒生效，无需重启。
5. **采集状态**按端点显示：
   - **采集正常**：最近一轮采集成功。
   - **采集失败**：最近一轮失败，检查网络可达性、端口、凭据和 BMC 本身。
   - **等待首轮采集**：已下发，尚未完成第一轮。
   - **未知**：无法读取状态，例如 hardware-health 不可达。
6. **漂移提示**：外部操作（如 `helm upgrade`）覆盖了配置时，页面提示与上次下发的版本不一致，需重新下发。
7. **历史与回滚**：列出历史下发版本，选择后回滚并下发。
8. **停用监控**：恢复 hardware-health 原配置，包括下发时被关闭的 NICo API 端点来源和健康上报。

## 4. 对接 Prometheus

抓取 `http://<health-service>.<namespace>.svc:9009/telemetry`。默认部署中命名空间为 `nico-system`，Service 为 `nico-nico-hardware-health`。服务级指标（`active_endpoints`、`discovery_endpoints`、`collector_fetch_failures_total`）由 `/metrics` 提供，需要时再加一个抓取端点。

ServiceMonitor（选择器标签请按 Service 上的实际标签填写）：

```yaml
apiVersion: monitoring.coreos.com/v1
kind: ServiceMonitor
metadata:
  name: pxeye-hardware-health
  namespace: nico-system
spec:
  selector:
    matchLabels:
      <label-key>: <label-value>   # 从 kubectl -n nico-system get svc nico-nico-hardware-health --show-labels 复制
  namespaceSelector:
    matchNames: [nico-system]
  endpoints:
    - port: <metrics-port-name>    # 对应 9009 的 Service 端口名
      path: /telemetry
      interval: 30s
```

普通 `scrape_config`：

```yaml
scrape_configs:
  - job_name: pxeye-hardware-health
    metrics_path: /telemetry
    scrape_interval: 30s
    static_configs:
      - targets: ["nico-nico-hardware-health.nico-system.svc:9009"]
```

## 5. Grafana 看板

在页面下载看板 JSON（电源框与交换机 BMC，各有中文和英文版）。在 Grafana 选择 **Dashboards → New → Import**，上传文件，并在提示时选择你的 Prometheus 数据源。看板过滤使用 `rack_id` 和 `endpoint_ip` 标签。

## 6. 指标字典

所有硬件指标均为 gauge，名称为 `carbide_hardware_health_<指标族>`。状态类指标的值恒为 1，状态在标签里（如 `chassis_health="ok"`），应按标签过滤而不是按数值。常见标签：`endpoint_key`、`endpoint_mac`、`endpoint_ip`、`rack_id`、`serial_number`、`collector_type`。

| 指标族 | 适用 | 含义 |
|---|---|---|
| `hw_powersupply_capacity_watts` | 电源框 | 各电源模块额定容量。 |
| `hw_powersupply_status_state` | 电源框 | 电源模块状态与健康（在标签中）。 |
| `hw_chassis_status_state` | 电源框 | 机箱状态、健康与电源状态（在标签中）。 |
| `hw_power_subsystem_status_state` | 电源框 | 电源子系统状态与健康（在标签中）。 |
| `hw_manager_status_state` | 电源框 | 管理控制器状态与固件版本（在标签中）。 |
| `hw_sensor_power_watts` | 两者 | 功率读数（电源框：总量及各模块输入输出；交换机 BMC：各芯片功率）。 |
| `hw_sensor_voltage_volts`、`hw_sensor_current_amperes` | 电源框 | 电压、电流读数，`sensor_name` 标识测点。 |
| `hw_sensor_temperature_celsius` | 两者 | 温度读数。 |
| `hw_sensor_rotational_rpm` | 电源框 | 风扇转速。 |
| `active_endpoints` | 服务级 | 当前正在采集的端点数。 |
| `discovery_endpoints` | 服务级 | 各发现阶段的端点数。 |
| `collector_fetch_failures_total` | 服务级 | 采集失败计数，可按 `increase(...) > 0` 告警。 |

传感器量程（`reading_range`）是设备量程，不是告警阈值。缺少某个硬件指标时，先看服务级指标：可能是采集失败，而不是硬件故障。

## 7. 填写示例

以下均为虚构。创建凭据 profile `bmc-readonly`，用户名 `monitor`。添加端点：

| 字段 | 值 |
|---|---|
| 类型 | 电源框 |
| IP / 端口 | 192.0.2.10 / 443 |
| MAC | 02:00:00:00:00:01 |
| SN | PS-EXAMPLE-01 |
| 机柜 | rack-a |
| 凭据 profile | bmc-readonly |

保存草稿、预览、下发，等待端点从“等待首轮采集”变为“采集正常”，再在 Grafana 导入电源框看板。

## 8. 注意事项

- 下发会重启 health Pod，请避开需要连续数据的时段。
- MAC 必须唯一，重复时无法保存。
- 密码不会显示或导出；Secret 丢失后需重新输入。
- 停用监控会恢复原配置，本页配置的端点将不再采集。
- 生产地址、序列号和凭据不要写入会离开现场的文档或工单。
