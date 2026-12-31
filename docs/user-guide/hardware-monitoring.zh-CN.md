---
page_id: hardware-monitoring
language: zh-CN
title: 硬件监控
description: 配置电源框和交换机 BMC 的监控端点与凭据，下发到 NICo hardware-health，并对接 Prometheus 与 Grafana。
navigation_group: configuration
updated_at: "2026-12-17"
product_version: "0.22.16"
---

# 硬件监控

[English](hardware-monitoring.md) · **简体中文** · [页面使用指南](README.zh-CN.md)

## 1. 在纳管设备中启用监控

在 **设备管理 → 纳管设备** 勾选一台或多台电源框或 NVSwitch，选择 **硬件监控 → 启用监控**。登记和导入只保存资料，不会自动启用监控。计算服务器和 DPU 不在此范围内。

## 2. 核对设备信息

监控复用控制器地址、账号和密码，默认使用 HTTPS 443。每台设备需要序列号和唯一的控制器 MAC，机柜可选。已登记设备可在 **地址管理** 中补录，或点击 **读取设备信息** 发起只读查询。若返回多个 MAC，请选择控制器管理口。保存资料后，已启用的设备显示 **待同步**，需重新勾选并确认同步。

## 3. 下发与排查

1. 核对预览中的新增、同步或移除项。未选择的已启用设备继续监控。有阻塞项时先修正资料，再重新预览。
2. 首次启用会把采集范围切换为 PXEye 管理的静态端点，并关闭 NICo API 发现、健康上报、日志和漏液采集。如有其他业务依赖，请取消。配置变化可能滚动重启采集服务，导致采集短暂中断，不会重启设备。
3. 在 **配置 → 硬件监控** 点击统计数字筛选设备，打开详情查看样本数和累计失败次数。下发成功仅表示配置已应用。采集异常时核对凭据和管理网络，状态未知时先检查服务就绪情况及指标接口。
4. 在纳管设备中选择 **停用监控**。停用最后一台会恢复接入前的采集配置。**下发记录** 可恢复历史设备清单，不恢复旧密码。旧版未关联设备的端点可从此处整体恢复到接入前配置。

PXEye 直接读取采集服务。请在 **硬件监控 → 监控设置** 复制集群内地址，自行配置 Prometheus 抓取。启用监控不会新建 Service 或 ServiceMonitor。

### 如何判断端点状态

监控页按等待采集、采集正常、采集异常和状态未知分组。点击顶部数量只看一组，再次点击恢复全部。每台设备显示最近 15 分钟的检查记录，每格 30 秒，悬停查看时间，打开详情可查看逐次状态。

- 采集异常表示采集后没有可用数据，或观察到新增传感器读取失败。累计失败次数包含历史记录。
- 状态未知表示采集服务、配置或读数无法核对，也可能是连续 3 分钟未观察到采集轮次增加。若站点采集周期较长，请先核对周期。
- 等待采集表示尚需观察首次或下一轮采集。已有历史样本也可能处于此状态。
- 采集正常表示 PXEye 观察到传感器采集轮次增加、有传感器和样本，且未观察到新增传感器读取失败。此状态无法证明全部硬件健康。

在 **硬件监控 → 监控设置 → 状态检查** 中修改检查间隔，选择新值后点击 **保存**。默认每 5 分钟检查一次，即使关闭页面也会继续检查已启用的设备。此设置不影响 NICo 的 BMC 采集周期。检查记录仅保存在内存中，PXEye 重启后重新积累。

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

在 **硬件监控 → 监控设置** 下载看板 JSON（电源框与交换机 BMC，各有中文和英文版）。在 Grafana 选择 **Dashboards → New → Import**，上传文件，并在提示时选择你的 Prometheus 数据源。看板过滤使用 `rack_id` 和 `endpoint_ip` 标签。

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
