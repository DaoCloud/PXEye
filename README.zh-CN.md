<p align="center"><img src="docs/assets/pxeye.svg" width="144" alt="PXEye"></p>
<h1 align="center">PXEye</h1>
<p align="center"><strong>See it. Plan it. Boot it.</strong></p>
<p align="center">基于 NVIDIA Infra Controller 的裸金属运维控制台。</p>
<p align="center"><a href="README.md">English</a> · <strong>简体中文</strong></p>
<p align="center"><a href="docs/features.zh-CN.md">功能说明</a> · <a href="#快速开始">快速开始</a> · <a href="docs/user-guide/README.zh-CN.md">使用指南</a> · <a href="docs/architecture.zh-CN.md">系统架构</a> · <a href="docs/README.zh-CN.md">文档中心</a></p>

PXEye 将设备发现、清单管理、地址规划和操作系统安装整合到统一界面。它基于 [NVIDIA Infra Controller（NICo）](https://docs.nvidia.com/infra-controller/documentation/home)，帮助基础设施团队从新到货硬件走到完成验收的操作系统交付，每次执行都有明确入口和持久安装记录。

PXEye 是独立社区项目。NICo 提供基础设施控制面，PXEye 提供操作界面、规划资源和流程编排。

![PXEye 机柜拓扑](docs/assets/screenshots/rack-topology.png)

*参考 GB200 NVL72 的管理视图示例，展示部分计算节点、NVLink 交换机、供电设备和管理服务器。设备标识、地址和任务状态为编写的展示数据。当前界面使用简体中文。*

## 为什么使用 PXEye？

- **看清硬件。** 用序列号识别设备，查看管理端点，按机柜组织设备。
- **先规划再执行。** 独立保存地址、目标系统和磁盘策略，通过明确操作改变硬件状态。
- **跟踪装机直至完成。** 每个任务保留实际配置、事件、控制台日志和验收结果，失败时保留证据以便恢复。

## 核心功能

| 模块 | 主要能力 |
| --- | --- |
| 机柜拓扑 | 展示服务器、DPU 端点、NVLink 交换机和供电框，持久保存人工排列。 |
| 发现与规划 | 独立导入 CSV 到货规划；观察 DHCP 端点、验证身份并纳管，按唯一 SN 一键匹配地址配置。 |
| 地址管理 | 维护 BMC 和主机管理地址规划，批量更新受支持的控制器并刷新实际信息。 |
| 网络管理 | 查看 NICo 网络段，创建装机子网并核对地址保留及 DHCP 前提。 |
| 操作系统 | 上传或从服务可访问目录导入 Ubuntu ISO，提取引导材料，登记 NICo OS 定义。 |
| 安装方案 | 复用磁盘选择、GPT/UEFI 分区、ext4/XFS 和安装默认值，创建任务时冻结逐机配置。 |
| 安装任务 | 按需准备硬件，分配或复用 Instance，启动无人值守安装，查看日志和 OS 验收结果。 |
| NICo 集群 | 在线 Chart / 离线上传部署、服务状态与验证后站点连接。 |
| 实例与站点 | 查询和回收 Instance，查看 Core 连接、客户端身份、存储和配套服务。 |

原生资源映射和硬件前提见[功能与支持边界](docs/features.zh-CN.md)。

## 快速开始

PXEye 可以先独立启动，再通过 [NICo 集群页面](docs/user-guide/nico-cluster.zh-CN.md) 在当前 Kubernetes 部署控制面；也可连接已有 NICo。先完成控制面与网络准备，再验证一台服务器安装并扩大批次。

### 开始前检查

- 已有 Kubernetes 集群、兼容管理客户端及 PXEye 持久存储；新部署选择在线来源或上传离线材料并填写 values，连接已有站点时准备 Core mTLS 凭据。
- 已核对目标主机序列号、CPU 架构、BMC MAC 和 PXE 接口永久 MAC。
- 已从实际控制面路径验证 BMC Redfish 身份及所需权限，并准备所选接管流程要求的凭据。
- 已确认 BMC 与主机引导网络的子网、网关、VLAN、Relay 和无冲突的地址分配方案。
- 已验证实际装机路径中的 DHCP 请求与回程，以及所需 HTTP、Core、DNS 和 NTP 服务。
- 已准备匹配目标架构的 EFI、Scout、ISO、kernel/initrd、自动安装配置及所需软件源。
- 已确认 RAID、稳定的系统盘选择规则、数据备份和允许清理的磁盘范围。
- 已配置安装材料挂载与发布地址，并准备目标系统的登录、回执和验收访问方式。

完整的发现、OS 写入及受管 DPU 分阶段检查、验证参考和交接填写栏见[装机前检查清单](docs/pre-installation-checklist.zh-CN.md)。

### 部署 PXEye

新建控制面使用[先启动 PXEye，再部署 NICo](docs/nico-deployment.zh-CN.md)；连接已有 NICo 使用[部署指南](docs/deployment.zh-CN.md)、[站点配置示例](examples/site.example.json)和[单副本清单](deploy/kubernetes.yaml)。两种方式均需配置可达的装机网络入口。

兼容的 `nico-admin-cli`、`grpcurl` 和 Helm 3 是镜像构建输入，不随源码分发；具体构建命令和挂载位置统一在部署指南维护。

### 首台装机

按[首台装机指南](docs/getting-started.zh-CN.md)操作一台专用设备：准备 OS、识别纳管、保存规划、安装并验证系统盘启动、SSH 和普通重启，保存任务证据后再扩大批次。

## 操作流程

1. **准备站点：** 核对 NICo 连接、DHCP relay、网络段和材料服务。
2. **准备 OS：** 导入 ISO，提取引导材料，登记 NICo 定义。
3. **识别并纳管：** 提前导入到货规划，发现 DHCP 端点、读取硬件身份并纳管，按 SN 匹配规划。
4. **保存规划：** 设置地址、目标 OS、安装方案和逐机覆盖配置。
5. **安装并验收：** 创建任务，核对目标设备和磁盘范围，跟踪执行直至 SSH 与普通重启验证完成。

发现、规划和安装各自独立。非服务器设备使用清单和地址管理流程，PXEye 不安装这些设备的 OS。

## 界面展示

### 设备管理

![设备清单与批量地址操作](docs/assets/screenshots/device-management.png)

### 安装任务

![安装批次、任务进度与控制台入口](docs/assets/screenshots/installation-tasks.png)

三张截图使用同一份示例数据。[参考集群场景](docs/reference-cluster.zh-CN.md)说明了示例范围和截图生成方法。

## 架构与支持范围

PXEye 使用 Python HTTP 后端、SQLite/WAL 和原生 JavaScript/CSS。同一服务提供界面与 API，无需前端构建步骤。NICo Core 管理基础设施生命周期状态；PXEye 保存设备规划、方案、任务快照、日志和展示布局。

当前版本为**技术预览**，采用单站点、单副本、单操作员模型，安装批次支持可配置并发（默认 5 台）。主要实机验证路径是 x86_64 UEFI 硬件上的 Ubuntu Server 24.04；ARM64、GB200/GB300 和其他 OEM 流程需要独立验证。地址更新依赖设备实际提供的 Redfish 或 NVOS 能力。

Kubernetes 创建、工作负载调度、固件分发、Fabric 配置和多租户 RBAC 不属于当前产品范围。详见[系统架构](docs/architecture.zh-CN.md)和[安全说明](SECURITY.zh-CN.md)。

## 系统架构与相关仓库

PXEye 是产品控制面，与持有基础设施生命周期状态的 NICo Core，以及 NICo 使用的 libredfish 客户端库协同工作。本节说明各部分如何配合，以及各类变更应落在哪个仓库。PXEye 自身的运行时与模块见[系统架构](docs/architecture.zh-CN.md)。

### 分层

| 层 | 组件 | 职责 |
| --- | --- | --- |
| 产品控制面 / UI | PXEye | 设备规划、OS 库、装机任务、按站点的装机模式（NICo 原生或 PXEye HTTP Boot）、BMC 写操作的动作网关、监控配置 |
| 基础设施控制面 | NICo Core（来自 infra-controller） | `nico-api`、带 NICo hook 的 Kea DHCP、PXE/iPXE 服务、Site Explorer、preingestion、machine / switch / power-shelf 控制器、hardware-health（Redfish、NVUE、NMX 遥测；`/metrics` 与 `/telemetry`） |
| 厂商适配 | libredfish | NICo 使用的 Redfish 客户端库；承载厂商相关的 Redfish 行为差异 |
| 设备 | 计算托盘（BMC 与主机）、电源架、交换机（BMC 与 NVOS） | 被管硬件 |
| 可观测性 | Prometheus 与 Grafana | Prometheus 抓取 hardware-health 的 `/telemetry`；Grafana 展示仪表盘 |

```text
 运维人员
    |
    v
+----------------------------+        +-------------------------------+
| PXEye（UI + 控制面）       |------->| Prometheus / Grafana          |
| 规划 - OS 库 - 任务        |  配置  +---------------+---------------+
| 站点装机模式               |                        ^ 抓取 /telemetry
| 动作网关（BMC 写操作）     |                        |
+--------+-------------+-----+                        |
         | API         | HTTP Boot（PXEye 模式）      |
         v             |                              |
+----------------------+--+                           |
| NICo Core                |---------------------------+
| nico-api - Kea+hook      |   hardware-health
| PXE/iPXE - Site Explorer |
| preingestion - 控制器    |
+-----------+--------------+
            | Redfish（经 libredfish）/ NVUE / NMX / DHCP / PXE
            v
+---------------------------------------------+
| 设备：计算托盘 BMC/主机、电源架、           |
| 交换机 BMC 与 NVOS                           |
+---------------------------------------------+
```

### 装机路径

| 路径 | 流程 |
| --- | --- |
| NICo 原生 | 设备由 NICo 探索并纳管（Site Explorer、preingestion），再通过 NICo 创建实例，由 NICo 驱动 DHCP、PXE/iPXE 与供给。PXEye 通过 NICo API 规划并编排。 |
| PXEye HTTP Boot | PXEye 通过 HTTP 提供引导材料，并向安装器下发 `nocloud-net` seed；目标机引导后从 PXEye 提供的介质安装，并向任务回报。安装本身不要求经过 NICo 纳管。 |

装机模式在 PXEye 中按站点选择。

### 相关仓库

| 名称 | 角色 | 我们使用的仓库 | 上游 |
| --- | --- | --- | --- |
| PXEye | 产品：OS 装机控制台、规划、动作网关、监控配置 | [DaoCloud/PXEye](https://github.com/DaoCloud/PXEye)（本仓库） | 无 |
| infra-controller | NICo 核心（Rust） | [SSmallMonster/infra-controller](https://github.com/SSmallMonster/infra-controller)（fork） | [dsx-ai-factory/infra-controller](https://github.com/dsx-ai-factory/infra-controller) |
| libredfish | NICo 使用的 Redfish 客户端库 | [SSmallMonster/libredfish](https://github.com/SSmallMonster/libredfish)（fork） | [dsx-ai-factory/libredfish](https://github.com/dsx-ai-factory/libredfish)（其本身 fork 自 [NVIDIA/libredfish](https://github.com/NVIDIA/libredfish)） |
| nvke | NVIDIA Kubernetes Engine 管理面 | [dsx-ai-factory/nvke](https://github.com/dsx-ai-factory/nvke) | 无（无 fork） |
| cluster-api-provider-nico | 为 NICo 裸金属节点供给的 Cluster API 基础设施 provider | [dsx-ai-factory/cluster-api-provider-nico](https://github.com/dsx-ai-factory/cluster-api-provider-nico) | 无（无 fork） |

### 变更归属

| 变更类型 | 仓库 |
| --- | --- |
| 新的 BMC 厂商差异 | libredfish，再更新 infra-controller 中的依赖版本 |
| NICo 的厂商/硬件适配、部署所需最小修复 | infra-controller（fork） |
| 装机流程、OS 库、装机模式、界面 | PXEye |
| 动作网关、BMC 写操作 | PXEye |
| 监控端点清单与仪表盘 | PXEye |
| 集群供给 / Kubernetes 层 | nvke、cluster-api-provider-nico：仅作参考，不修改 |

### 分支与交付约定

- PXEye 基于已提交的源码构建，见[仓库规则](AGENTS.md)。

## 项目文档

所有公开项目文档均提供英文和简体中文。操作指南、设计参考和贡献说明统一收录在[文档中心](docs/README.zh-CN.md)。[变更记录](CHANGELOG.zh-CN.md)按能力里程碑组织。

### 页面使用指南

按菜单查看功能用途、字段填写和操作步骤，完整目录见[使用指南索引](docs/user-guide/README.zh-CN.md)。

| 页面 | 使用文档 |
| --- | --- |
| 机柜拓扑 | [机柜分组、设备定位与排列](docs/user-guide/rack-topology.zh-CN.md) |
| 安装任务 | [选择设备、执行安装与查看结果](docs/user-guide/installation-tasks.zh-CN.md) |
| 设备管理 | [规划导入、发现纳管、地址与系统配置](docs/user-guide/device-management.zh-CN.md) |
| 实例管理 | [实例查询与退租回收](docs/user-guide/instance-management.zh-CN.md) |
| 操作系统 | [导入 ISO、准备与启用 OS](docs/user-guide/operating-systems.zh-CN.md) |
| 网络管理 | [子网创建、地址保留与 DHCP 前提](docs/user-guide/network-management.zh-CN.md) |
| 安装方案 | [OS、选盘、分区与登录默认值](docs/user-guide/installation-profiles.zh-CN.md) |
| 站点设置 | [连接、存储与安装并发](docs/user-guide/site-settings.zh-CN.md) |
| NICo 集群 | [部署服务与连接站点](docs/user-guide/nico-cluster.zh-CN.md) |

## 参与项目

开发原则和评审要求见[贡献指南](CONTRIBUTING.zh-CN.md)。提出修改时，请说明目标 NICo 版本、设备能力和验证范围。欢迎补充文档和硬件兼容报告。

## 项目状态与许可证

PXEye 当前为技术预览，采用 [Apache-2.0 许可证](LICENSE)。依赖和第三方资产保留各自许可证。安全报告流程见[安全说明](SECURITY.zh-CN.md)。
