# HTTP boot mode: kernel parameters

**English** · [简体中文](http-boot-kernel-parameters.zh-CN.md)

In HTTP boot mode PXEye serves `grub.cfg` per task. The kernel command line it renders is:

```text
linux /m/<os>/kernel ip=dhcp autoinstall <iso-param>=<base>/m/<os>/install.iso cloud-config-url=/dev/null ds=nocloud-net\;s=<base>/seed/<task>/<token>/ console=tty0
```

## Parameter ownership

| Parameter | Consumer | Purpose |
| --- | --- | --- |
| `ip=` | Kernel / initramfs | Bring the boot interface up with DHCP before the live environment is fetched. |
| `iso-url=` or `url=` | casper (`scripts/casper` in the initrd) | Download the live ISO. Exactly one of the two is rendered, see below. |
| `cloud-config-url=/dev/null` | cloud-init | Always rendered, next to the ISO parameter. cloud-init looks up `cloud-config-url` before `url`, so it takes `/dev/null` and no longer consumes `url=`. Same approach as the NICo-mode parameters. |
| `ds=nocloud-net;s=` | cloud-init | Fetch the per-task seed (`user-data`, `meta-data`, `vendor-data`). |
| `autoinstall` | subiquity | Run the installer without interactive prompts. |
| `console=` | Kernel | Console devices. |

`url=` is understood by every casper, but cloud-init also reads `url=` from the command line
(`attempt_cmdline_url`, once in `init-local` and once in `init-network`) and downloads the whole ISO
for it. Without further measures, `url=` would transfer the ISO three times. Two independent
measures prevent this and are stacked:

* `cloud-config-url=/dev/null` is always rendered. cloud-init searches `cloud-config-url` first and
  `url` second, so it stops at `/dev/null` and never reads `url=`. Even with `url=` the ISO is
  transferred once.
* `iso-url=` is still preferred when supported. casper accepts it as a synonym of `url=` (added to
  avoid exactly this) and cloud-init ignores it, so correctness does not depend on cloud-init's
  lookup behaviour.

Stacked, the ISO is transferred once with either parameter, and the runtime fallback to `url=`
costs no extra transfers.

## Which parameter is rendered

* The default is `url=`.
* When an OS is prepared (and for already prepared OS records, in the background after start-up or
  when first needed) PXEye inspects that ISO's own initrd: it decompresses the cpio archives and
  looks for `iso-url=<glob>)` / `url=<glob>)` branches in `scripts/casper` (Ubuntu 24.04 uses
  `iso-url=*.iso)`) and records the glob text. Only a positive detection allows `iso-url=`, and
  only when the complete ISO URL being rendered matches a recorded glob (shell `case` semantics,
  `fnmatch.fnmatchcase`); otherwise `url=` is rendered with reason `glob_mismatch`. Results
  carry a `probe_version`; records from an older rule version (or without a glob) are treated as
  unknown and probed again automatically by the start-up backfill. A failed, unparsable, non-casper or unknown result keeps `url=`; until the
  detection finishes `url=` is rendered. The result (`supported` / `unsupported` / `unknown`, time,
  evidence summary) is stored on the OS record as `boot_capabilities`.
* Detection result, the automatic "iso-url unavailable" marker and the operator switch are not
  stored in the OS record but in
  `<data>/config/boot-capabilities/<os_id>.json`, together with the sha256 of the initrd they
  belong to; another initrd invalidates them and triggers a new probe. The OS list API merges them
  into its read-only output. Fields an earlier version wrote into the record are copied to the
  side file once; the record is not rewritten.
* The parameter name comes from one place (`ISO_PARAM_DEFAULT` / `ISO_PARAM_PREFERRED` in
  `pxeye/services/os_library.py`, chosen by `iso_param_choice`).

## Automatic fallback

If a task rendered `iso-url=`, the kernel and initrd were fully served, and no ISO request (`iso_get`
event) arrives within the window (`http_install.timers.iso_fetch`, default 600 seconds), PXEye:

1. marks the OS as "iso-url unavailable" (reason, time, task id; shown read-only on the Operating
   systems page, no confirmation needed);
2. re-arms the task's boot claim and restarts the host once more through the ActionGateway
   (purpose `iso_param_fallback`) with a rewritten one-time HTTP boot override, now rendering `url=`;
3. restarts the shim / kernel / initrd observation and the erase-gate time budget for the new boot.

This happens before the erase gate, so no disk has been touched. The fallback restart has its own
budget of one and does not use the two restarts of the normal flow (first boot and first-miss
retry), so a task has at most three pre-gate restarts. If no ISO request follows the fallback, the
task stops as "needs attention" without erasing anything. An unknown result of a write is never
replayed. Later tasks of that OS render `url=` directly.

## Manual controls

The ISO parameter is fully automatic (detection plus runtime fallback); the Operating systems page
offers no manual switch and no longer shows the parameter or detection details.

* If a task fell back to `url=`, that OS row shows "Install compatibility mode: switched to the
  generic ISO parameter automatically" with a **Clear fallback marker (清除回退标记)** button. It
  clears the "unavailable" marker and probes again; use it after replacing the ISO or fixing the
  cause. The row shows nothing extra otherwise.
* Emergency override via API (no page entry): `POST /api/operating-systems/iso-param` sets the
  per-OS policy (`auto` or `force_url`); `POST /api/operating-systems/redetect` clears the marker
  and re-detects.

The normal flow needs no operator action. NICo mode does not render
this `grub.cfg` and is unaffected.
