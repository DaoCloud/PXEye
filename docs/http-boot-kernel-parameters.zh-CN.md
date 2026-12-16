# HTTP 引导模式：内核参数

[English](http-boot-kernel-parameters.md) · **简体中文**

HTTP 引导模式下，PXEye 按任务下发 `grub.cfg`，渲染出的内核命令行为：

```text
linux /m/<os>/kernel ip=dhcp autoinstall <iso 参数>=<base>/m/<os>/install.iso cloud-config-url=/dev/null ds=nocloud-net\;s=<base>/seed/<task>/<token>/ console=tty0
```

## 参数归属

| 参数 | 由谁消费 | 作用 |
| --- | --- | --- |
| `ip=` | 内核 / initramfs | 在取得 live 环境前用 DHCP 启动引导网口。 |
| `iso-url=` 或 `url=` | casper（initrd 内的 `scripts/casper`） | 下载 live ISO。二者只渲染其一，见下文。 |
| `cloud-config-url=/dev/null` | cloud-init | 固定渲染，紧挨 ISO 参数。cloud-init 先查 `cloud-config-url`、再查 `url`，取到 `/dev/null` 后不再读 `url=`。与 NICo 模式做法一致。 |
| `ds=nocloud-net;s=` | cloud-init | 获取本任务的 seed（`user-data`、`meta-data`、`vendor-data`）。 |
| `autoinstall` | subiquity | 免交互运行安装器。 |
| `console=` | 内核 | 控制台设备。 |

所有 casper 都认 `url=`，但 cloud-init 也会读取命令行里的 `url=`（`attempt_cmdline_url`，在
`init-local` 和 `init-network` 各一次）并把整个 ISO 下载下来，所以只用 `url=` 时 ISO 会被传输 3 次。
有两道互相独立的措施，叠加使用：

* 固定渲染 `cloud-config-url=/dev/null`。cloud-init 先查 `cloud-config-url`、再查 `url`，查到
  `/dev/null` 就停，不会读 `url=`。即使用 `url=`，ISO 也只传输 1 次。
* 仍优先 `iso-url=`（检测支持时）。casper 把它当作 `url=` 的同义参数（正是为了避开这一点），cloud-init
  不认它，因此不依赖 cloud-init 的查找行为。

两者叠加后，无论用哪个参数 ISO 都只传输 1 次，运行期回退到 `url=` 也不会多下载。

## 渲染哪个参数

* 默认是 `url=`。
* 准备 OS 时（已准备好的旧记录则在启动后后台补测，或首次需要时补测）PXEye 检查该 ISO 自己的
  initrd：解压其中的 cpio，在 `scripts/casper` 里找 `iso-url=<glob>)` / `url=<glob>)` 分支（Ubuntu 24.04 为
  `iso-url=*.iso)`）并记录 glob 原文。只有正向检测到、且实际要渲染的完整 ISO URL 能按 shell
  `case` 语义（`fnmatch.fnmatchcase`）匹配记录的 glob 时才用 `iso-url=`，否则渲染 `url=`，原因为
  `glob_mismatch`。结果带 `probe_version`；旧规则版本或没有 glob 的记录视为未知，启动后的回填会
  自动重测。探测失败、无法解析、非 casper 或结果未知一律 `url=`，检测完成前也是 `url=`。
  结果（`supported` / `unsupported` / `unknown`、时间、依据摘要）记录在 OS 记录的
  `boot_capabilities` 中。
* 检测结果、自动“iso-url 不可用”标记和人工开关不写进 OS 记录，而是存到 `<data>/config/boot-capabilities/<os_id>.json`，并记录所属
  initrd 的 sha256；initrd 变化后结果与标记自动失效并重新探测。OS 列表 API 把它们合并进只读输出。
  旧版本写进记录的字段只一次性复制到旁路文件，不改写 OS 记录。
* 参数名只来自一处（`pxeye/services/os_library.py` 中的 `ISO_PARAM_DEFAULT` /
  `ISO_PARAM_PREFERRED`，由 `iso_param_choice` 选择）。

## 自动回退

任务渲染了 `iso-url=`，kernel 与 initrd 已完整取走，但在窗口期（`http_install.timers.iso_fetch`，
默认 600 秒）内没有收到该任务的 ISO 请求（`iso_get` 事件）时，PXEye 自动：

1. 把该 OS 标记为“iso-url 不可用”（原因、时间、任务号；在“操作系统”页只读展示，无需确认）；
2. 重新放行该任务的引导凭据，并经 ActionGateway（purpose 为 `iso_param_fallback`）重写一次性 HTTP
   启动覆盖后再重启一次主机，本次改用 `url=`；
3. 为新一轮引导重新计时 shim / kernel / initrd 观察与擦盘门禁预算。

此时尚未到擦盘门禁，磁盘未被改动。回退重启使用独立的 1 次额度，不占正常流程的 2 次重启（首次引导与
首次未命中重试），因此一个任务门禁前最多重启 3 次。回退后仍无 ISO 请求，任务转“需要处理”，不擦盘；
写入结果未知时不会重放。之后该 OS 的新任务直接使用 `url=`。

## 人工开关

ISO 参数全自动选择（探测加运行期回退）；“操作系统”页不提供手工开关，也不再展示参数和探测细节。

* 若任务曾自动回退为 `url=`，该 OS 行显示“装机兼容模式：已自动改用通用 ISO 参数”，并提供
  **清除回退标记**按钮：清除“不可用”标记并重新探测，更换 ISO 或排除问题后使用。其余情况不显示。
* 应急时可调用 API（页面无入口）：`POST /api/operating-systems/iso-param` 设置 OS 级策略
  （`auto` 或 `force_url`）；`POST /api/operating-systems/redetect` 清除标记并重新探测。

正常流程无需人工介入。NICo 模式不渲染此 `grub.cfg`，不受影响。
