<p align="center"><img src="docs/assets/pxeye.svg" width="144" alt="PXEye"></p>
<h1 align="center">PXEye</h1>
<p align="center"><strong>See it. Plan it. Boot it.</strong></p>
<p align="center">A bare-metal operations console for NVIDIA Infra Controller.</p>
<p align="center"><strong>English</strong> · <a href="README.zh-CN.md">简体中文</a></p>
<p align="center"><a href="docs/features.md">Features</a> · <a href="#getting-started">Getting started</a> · <a href="docs/user-guide/README.md">User guides</a> · <a href="docs/architecture.md">Architecture</a> · <a href="docs/README.md">Documentation</a></p>

PXEye brings device discovery, inventory, address planning and operating-system installation into one interface. Built on [NVIDIA Infra Controller (NICo)](https://docs.nvidia.com/infra-controller/documentation/home), it helps infrastructure teams move from newly arrived hardware to verified OS delivery, with explicit execution steps and persistent installation records.

PXEye is an independent community project. NICo provides the infrastructure control plane; PXEye provides the operator interface, planning resources and workflow orchestration.

![PXEye rack topology](docs/assets/screenshots/rack-topology.png)

*An illustrative management view inspired by GB200 NVL72, showing a subset of compute, NVLink and power equipment alongside management servers. Identifiers, addresses and task states are authored examples. The interface currently uses Simplified Chinese.*

## Why PXEye?

- **Understand the hardware.** Identify devices by serial number, inspect management endpoints and organize equipment by rack.
- **Plan before executing.** Save addresses, target systems and disk policies independently of hardware changes. Apply them through explicit operations.
- **Follow installation to completion.** Keep the effective configuration, events, console logs and acceptance results with each task. Retain failure evidence for recovery.

## Features

| Area | What you can do |
| --- | --- |
| Rack topology | View servers, DPU endpoints, NVLink switches and power shelves; persist manual device ordering. |
| Discovery and planning | Import arrival CSV plans separately; discover DHCP endpoints, verify identity and enroll devices, then match address configuration by unique SN. |
| Address management | Maintain planned BMC and host management addresses; update supported controllers and refresh observed details in batches. |
| Networks | Inspect NICo network segments, create installation subnets and review reservations and DHCP prerequisites. |
| Operating systems | Upload or import Ubuntu ISOs from a service-accessible directory, extract boot artifacts, and register NICo OS definitions. |
| Installation profiles | Reuse disk-selection, GPT/UEFI partitioning, ext4/XFS and installation defaults; freeze resolved device settings when creating tasks. |
| Installation tasks | Prepare hardware when needed, allocate or reuse Instances, launch unattended installation, and inspect logs and OS acceptance results. |
| NICo cluster | Deploy online Charts or uploaded offline material, inspect service status and connect site settings. |
| Instances and site | Inspect and release Instances; view Core connectivity, client identity, storage and supporting services. |

See [Features and support boundaries](docs/features.md) for native resource mappings and hardware requirements.

## Getting started

PXEye can start independently and use the [NICo cluster page](docs/user-guide/nico-cluster.md) to deploy the control plane in its current Kubernetes cluster, or connect to existing NICo services. Prepare the control plane and installation networks, verify one server, then expand the batch.

### Before you begin

- An existing Kubernetes cluster, compatible client tools and persistent PXEye storage are available; choose an online Chart source or upload offline material and provide its values; use Core mTLS credentials for an existing site.
- Target server serial numbers, CPU architectures and permanent BMC/PXE MAC addresses are verified.
- The actual control-plane path can verify BMC Redfish identity and permissions, with the credentials required by the selected ingestion workflow.
- BMC and host boot networks have agreed subnets, gateways, VLANs, relays and conflict-free address allocations.
- The actual installation path supports DHCP requests and replies plus the required HTTP, Core, DNS and NTP services.
- Matching EFI, Scout, ISO, kernel/initrd, unattended-install settings and software sources are prepared for the target architecture.
- RAID arrangements, stable system-disk selection rules, backups and permitted cleanup scope are confirmed.
- Artifact mounts and publication URLs are configured alongside OS login, installer callbacks and acceptance access.

Use the [full pre-installation checklist](docs/pre-installation-checklist.md) for the discovery, OS-writing and managed-DPU stages, with verification references and handoff fields.

### Deploy PXEye

For a new control plane, follow [Start PXEye and deploy NICo](docs/nico-deployment.md). For an existing NICo site, follow the [deployment guide](docs/deployment.md) with the [site configuration](examples/site.example.json) and [single-replica manifest](deploy/kubernetes.yaml). Configure reachable installation network entry points in either case.

Compatible `nico-admin-cli`, `grpcurl` and Helm 3 binaries are build inputs; they are not bundled in the source repository. Build commands and mount locations are maintained in the deployment guide.

### Install your first server

Follow [Install your first server](docs/getting-started.md) on a dedicated device: prepare its OS, identify and enroll it, save its plan, then install and verify system-disk boot, SSH and a normal reboot. Retain the task evidence before expanding the batch.

## Operator workflow

1. **Prepare the site:** verify NICo connectivity, DHCP relay, network segments and artifact delivery.
2. **Prepare an OS:** import an ISO, prepare boot artifacts and register its NICo definition.
3. **Identify and enroll:** import arrival plans, discover DHCP endpoints, retrieve hardware identity, enroll devices and match plans by SN.
4. **Save the plan:** choose addresses, the target OS, an installation profile and device overrides.
5. **Install and verify:** create a task, review its target and disk scope, then follow execution through SSH and normal-reboot verification.

Discovery, planning and installation have separate responsibilities. Non-server equipment uses the inventory and address workflow; PXEye does not install its OS.

## Interface

### Device management

![Device management with inventory and address operations](docs/assets/screenshots/device-management.png)

### Installation tasks

![Installation batches, task progress and console links](docs/assets/screenshots/installation-tasks.png)

These images share the same illustrative dataset. The [reference scenario](docs/reference-cluster.md) explains its scope and how to reproduce the captures.

## Architecture and support

PXEye uses a Python HTTP backend, SQLite/WAL persistence and native JavaScript/CSS. The service serves both the UI and API; no frontend build step is required. NICo Core owns infrastructure lifecycle state. PXEye stores device plans, profiles, task snapshots, logs and display layout.

The current **technical preview** targets a single site, one service replica and a single operator, with configurable installation concurrency within a batch (default: 5). The principal physical validation path is Ubuntu Server 24.04 on x86_64 UEFI hardware. ARM64, GB200/GB300 and other OEM workflows require separate validation. Address operations depend on each device's Redfish or NVOS capabilities.

Kubernetes provisioning, workload scheduling, firmware distribution, fabric configuration and multi-tenant RBAC are outside the current product scope. See [Architecture](docs/architecture.md) and [Security](SECURITY.md).

## System architecture and related repositories

PXEye is the product control plane. It works with NICo Core, which owns infrastructure lifecycle state, and with the libredfish client library that NICo uses. This section shows how the pieces fit together and where each kind of change belongs. For PXEye's own runtime and modules, see [Architecture](docs/architecture.md).

### Layers

| Layer | Component | Responsibility |
| --- | --- | --- |
| Product control plane / UI | PXEye | Device planning, OS library, install tasks, per-site install mode (NICo native or PXEye HTTP Boot), action gateway for BMC writes, monitoring configuration |
| Infrastructure control plane | NICo Core (from infra-controller) | `nico-api`, Kea DHCP with the NICo hook, PXE/iPXE service, Site Explorer, preingestion, machine / switch / power-shelf controllers, hardware-health (Redfish, NVUE and NMX telemetry; `/metrics` and `/telemetry`) |
| Vendor adaptation | libredfish | Redfish client library used by NICo; carries vendor-specific Redfish behavior |
| Devices | Compute trays (BMC and host), power shelves, switches (BMC and NVOS) | Managed hardware |
| Observability | Prometheus and Grafana | Prometheus scrapes hardware-health `/telemetry`; Grafana renders dashboards |

```text
 Operator
    |
    v
+----------------------------+        +-------------------------------+
| PXEye (UI + control plane) |------->| Prometheus / Grafana          |
| plan - OS library - tasks  |  cfg   +---------------+---------------+
| site install mode          |                        ^ scrape /telemetry
| action gateway (BMC writes)|                        |
+--------+-------------+-----+                        |
         | API         | HTTP Boot (PXEye mode)       |
         v             |                              |
+----------------------+--+                           |
| NICo Core                |---------------------------+
| nico-api - Kea+hook      |   hardware-health
| PXE/iPXE - Site Explorer |
| preingestion - controllers
+-----------+--------------+
            | Redfish (via libredfish) / NVUE / NMX / DHCP / PXE
            v
+---------------------------------------------+
| Devices: compute tray BMC/host, power shelf,|
| switch BMC and NVOS                          |
+---------------------------------------------+
```

### Install paths

| Path | Flow |
| --- | --- |
| NICo native | Devices are explored and ingested by NICo (Site Explorer, preingestion), then an instance is created through NICo, which drives DHCP, PXE/iPXE and provisioning. PXEye plans and orchestrates through the NICo API. |
| PXEye HTTP Boot | PXEye serves the boot material over HTTP and hands the installer a `nocloud-net` seed; the target boots, installs from PXEye-served media and reports back to the task. NICo ingestion is not required for the install itself. |

The install mode is chosen per site in PXEye.

### Related repositories

| Name | Role | Repository we use | Upstream |
| --- | --- | --- | --- |
| PXEye | Product: OS install console, planning, action gateway, monitoring configuration | [DaoCloud/PXEye](https://github.com/DaoCloud/PXEye) (this repository) | None |
| infra-controller | NICo core (Rust) | [SSmallMonster/infra-controller](https://github.com/SSmallMonster/infra-controller) (fork) | [dsx-ai-factory/infra-controller](https://github.com/dsx-ai-factory/infra-controller) |
| libredfish | Redfish client library used by NICo | [SSmallMonster/libredfish](https://github.com/SSmallMonster/libredfish) (fork) | [dsx-ai-factory/libredfish](https://github.com/dsx-ai-factory/libredfish) (itself a fork of [NVIDIA/libredfish](https://github.com/NVIDIA/libredfish)) |
| nvke | NVIDIA Kubernetes Engine management plane | [dsx-ai-factory/nvke](https://github.com/dsx-ai-factory/nvke) | None (no fork) |
| cluster-api-provider-nico | Cluster API infrastructure provider that provisions NICo bare-metal nodes | [dsx-ai-factory/cluster-api-provider-nico](https://github.com/dsx-ai-factory/cluster-api-provider-nico) | None (no fork) |

### Where changes go

| Change type | Repository |
| --- | --- |
| New BMC vendor quirk | libredfish, then update the dependency revision in infra-controller |
| Vendor/hardware adaptation in NICo, minimal deployment fix | infra-controller (fork) |
| Install workflow, OS library, install modes, UI | PXEye |
| Action gateway, BMC write operations | PXEye |
| Monitoring endpoint inventory and dashboards | PXEye |
| Cluster provisioning / Kubernetes layer | nvke, cluster-api-provider-nico: reference only, no changes |

### Branch and delivery conventions

- PXEye builds from committed source; see the [repository rules](AGENTS.md).

## Documentation

All public project documentation is available in English and Simplified Chinese. Start with the [documentation index](docs/README.md) for operational guides, design references and contribution information. The [changelog](CHANGELOG.md) records capability milestones.

### Page guides

Browse by menu for purpose, field values and actions. See the [user guide index](docs/user-guide/README.md) for the complete list.

| Page | Guide |
| --- | --- |
| Rack topology | [Rack groups, device lookup and ordering](docs/user-guide/rack-topology.md) |
| Tasks | [Select devices, install and inspect results](docs/user-guide/installation-tasks.md) |
| Devices | [Plan import, enrollment, addresses and system configuration](docs/user-guide/device-management.md) |
| Instances | [Inspect instances and reclaim devices](docs/user-guide/instance-management.md) |
| Operating systems | [Import ISOs, prepare and enable OS versions](docs/user-guide/operating-systems.md) |
| Networks | [Subnet creation, reservations and DHCP prerequisites](docs/user-guide/network-management.md) |
| Installation profiles | [OS, disk, partition and login defaults](docs/user-guide/installation-profiles.md) |
| Site settings | [Connections, storage and installation concurrency](docs/user-guide/site-settings.md) |
| NICo cluster | [Deploy services and connect a site](docs/user-guide/nico-cluster.md) |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for development principles and change-review expectations. Include the target NICo version, device capabilities and validation scope when proposing a change. Documentation improvements and hardware compatibility reports are welcome.

## Project status and license

PXEye is a technical preview licensed under [Apache-2.0](LICENSE). Dependencies and third-party assets retain their own licenses. See [Security](SECURITY.md) for the current reporting process.
