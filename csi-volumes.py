"""Show where the CSI volumes are attached according to vCenter, and detach them by hand.

Run it inside a plugin allocation, which already has the vCenter credentials:

    nomad alloc exec -task driver <plugin-alloc-id> csi-volumes [list] [--all-datastores] [--json]
    nomad alloc exec -i -t -task driver <plugin-alloc-id> csi-volumes detach <volume> [--vm <vm>]
    nomad alloc exec -i -t -task driver <plugin-alloc-id> csi-volumes detach-vm <vm>
    nomad alloc exec -i -t -task driver <plugin-alloc-id> csi-volumes attach <volume> --vm <vm>
    nomad alloc exec -i -t -task driver <plugin-alloc-id> csi-volumes cbt-off <volume>

Nomad's `nomad volume status` shows which allocation claims a volume; this shows which VM
the disk is really attached to, which can differ (e.g. a VM that went down still has it).
`list` is read-only. The other commands change vCenter (never the disk files' contents)
after showing what will happen and asking for confirmation.
"""
import argparse
import json
import os
import re
import socket
import sys

# Only warnings and errors on stderr; the report goes to stdout.
if "-v" not in sys.argv and "--verbose" not in sys.argv:
    os.environ["LOG_LEVEL"] = "WARNING"

from pyVim.task import WaitForTask  # noqa: E402
from pyVmomi import vim, vmodl  # noqa: E402

import tools.diskmanager  # noqa: E402
import tools.disks  # noqa: E402
import tools.errors  # noqa: E402
import tools.logutil  # noqa: E402

COMMANDS = ("list", "detach", "detach-vm", "attach", "cbt-off")


def _retrieve(content, obj_type, paths):
    """{moId: (object, {path: value})} for all objects of obj_type, in one PropertyCollector call."""
    view = content.viewManager.CreateContainerView(content.rootFolder, [obj_type], True)
    try:
        pc = vmodl.query.PropertyCollector
        spec = pc.FilterSpec(
            objectSet=[pc.ObjectSpec(obj=view, skip=True, selectSet=[
                pc.TraversalSpec(name="view", path="view", skip=False, type=vim.view.ContainerView)])],
            propSet=[pc.PropertySpec(type=obj_type, all=False, pathSet=paths)],
        )
        return {o.obj._moId: (o.obj, {p.name: p.val for p in o.propSet or []})
                for o in content.propertyCollector.RetrieveContents([spec])}
    finally:
        view.Destroy()


def attachments(content):
    """{disk file path: [attachment dict, ...]} for every virtual disk of every VM.

    Keys starting with '_' hold the vSphere objects needed to detach; they are not printed.
    """
    hosts = {moid: props.get("name", moid) for moid, (_, props) in _retrieve(content, vim.HostSystem, ["name"]).items()}
    result = {}
    vms = _retrieve(content, vim.VirtualMachine,
                    ["name", "runtime.powerState", "runtime.connectionState", "runtime.host", "config.hardware.device",
                     "guest.disk", "layoutEx"])
    for moid, (vm, props) in vms.items():
        host = props.get("runtime.host")
        fs_usage = _guest_fs_usage(props.get("guest.disk"))
        allocated = _allocated_bytes(props.get("layoutEx"))
        for dev in props.get("config.hardware.device") or []:
            if not isinstance(dev, vim.vm.device.VirtualDisk):
                continue
            path = getattr(dev.backing, "fileName", None)
            if not path:
                continue
            result.setdefault(path, []).append({
                "vm": props.get("name", moid),
                "power": str(props.get("runtime.powerState", "unknown")),
                "connection": str(props.get("runtime.connectionState", "unknown")),
                "host": hosts.get(host._moId, host._moId) if host is not None else "-",
                "unit": dev.unitNumber,
                "disk_mode": getattr(dev.backing, "diskMode", None) or "-",
                "multi_writer": getattr(dev.backing, "sharing", None) == "sharingMultiWriter",
                "path": path,
                "fs_size_gib": _gib(fs_usage.get(dev.key, (None, None))[0]),
                "fs_used_gib": _gib(fs_usage.get(dev.key, (None, None))[1]),
                "allocated_gib": _gib(allocated.get(dev.key)),
                "_vm": vm,
                "_device": dev,
            })
    return result


def _gib(n):
    return None if n is None else round(n / 2**30, 1)


def _guest_fs_usage(guest_disks):
    """{virtual disk key: (filesystem size, used bytes)} from VMware Tools in the VM.

    Needs VMware Tools / open-vm-tools running in the VM and vSphere 7.0+ (the disk mappings).
    A filesystem is mounted several times (bind mounts); they all report the same numbers.
    """
    usage = {}
    for d in guest_disks or []:
        for m in getattr(d, "mappings", None) or []:
            if d.capacity:
                usage.setdefault(m.key, (d.capacity, d.capacity - (d.freeSpace or 0)))
    return usage


def _allocated_bytes(layout):
    """{virtual disk key: bytes the disk takes on the datastore} from the VM's file layout.

    For a thin disk this is what has been written to it, including data the filesystem has
    deleted since (unless the guest trims/discards); for a thick disk it is the full size.
    """
    if layout is None:
        return {}
    sizes = {f.key: f.size or 0 for f in layout.file or []}
    out = {}
    for disk in layout.disk or []:
        files = {k for unit in disk.chain or [] for k in unit.fileKey or []}
        out[disk.key] = sum(sizes.get(k, 0) for k in files)
    return out


def volumes(storage, datastores, verbose=False):
    """One dict per FCD on the given datastores."""
    out = []
    for ds in datastores:
        try:
            ids = storage.ListVStorageObject(datastore=ds)
        except Exception as exc:
            print(f"warning: cannot list volumes on datastore {ds.name}: {tools.errors.describe(exc)}", file=sys.stderr)
            continue
        stale = []
        for i in ids:
            try:
                cfg = storage.RetrieveVStorageObject(id=i, datastore=ds).config
            except vim.fault.NotFound:
                stale.append(i.id)
                continue
            except Exception as exc:
                print(f"warning: cannot read volume {i.id} on {ds.name}: {tools.errors.describe(exc)}", file=sys.stderr)
                continue
            out.append({
                "volume": cfg.name or i.id,
                "datastore": ds.name,
                "size_gib": round((cfg.capacityInMB or 0) / 1024, 1),
                "provisioning": getattr(cfg.backing, "provisioningType", None) or "-",
                "cbt": bool(getattr(cfg, "changedBlockTrackingEnabled", False)),
                "fcd_id": i.id,
                # The disk file on the datastore, e.g. "fcd/0a1b2c3d....vmdk" (ESXi errors and the
                # datastore browser show this name, not the volume name).
                "file": cfg.backing.filePath.split("]", 1)[-1].strip(),
                "path": cfg.backing.filePath,
                "_id": i,
                "_datastore": ds,
            })
        if stale:
            # The FCD catalog of the datastore still lists disks whose files are gone.
            print(f"warning: datastore {ds.name}: {len(stale)} volume IDs in its FCD catalog no longer exist "
                  f"(stale catalog entries; a vSphere admin can clean them up by reconciling the datastore "
                  f"inventory){': ' + ', '.join(stale) if verbose else '; -v lists them'}", file=sys.stderr)
    return out


def volume_flags(attached):
    """Warnings about the volume as a whole."""
    if len(attached) > 1 and any(not a["multi_writer"] for a in attached):
        return ["ATTACHED_TO_SEVERAL_VMS"]
    return []


def attachment_flags(a):
    """Warnings about one attachment."""
    notes = []
    if a["power"] != "poweredOn":
        notes.append(f"VM_{a['power'].upper()}")
    if a["connection"] != "connected":
        notes.append(f"HOST_{a['connection'].upper()}")
    if a["disk_mode"] == "persistent":
        notes.append("IN_VM_BACKUPS")
    return notes


def _public(d):
    return {k: v for k, v in d.items() if not k.startswith("_")}


def _fs_used(a):
    if a["fs_used_gib"] is None:
        return "-"
    pct = round(100 * a["fs_used_gib"] / a["fs_size_gib"]) if a["fs_size_gib"] else 0
    return f"{a['fs_used_gib']:g}G ({pct}%)"


def _print_table(header, table):
    widths = [max(len(str(c)) for c in col) for col in zip(header, *table)] if table else [len(h) for h in header]
    for line in [header] + table:
        print("  ".join(str(c).ljust(w) for c, w in zip(line, widths)).rstrip())


def _datastores(manager, args):
    """The datastores to look at, or None after printing why there are none."""
    if args.all_datastores:
        return manager._list_datastores()
    if manager.datastore:
        return [manager.datastore]
    print(f"error: datastore '{args.datastore or os.getenv('VMWARE_DATASTORE') or '<unset>'}' not found; "
          f"use --datastore or --all-datastores. Available: {manager._available_datastores_str()}", file=sys.stderr)
    return None


def _datastore_summary(datastores):
    names = sorted(ds.name for ds in datastores)
    return ", ".join(names) if len(names) <= 3 else f"{len(names)} datastores"


# ----------------------------------------------------------------------------- list

def cmd_list(manager, args):
    datastores = _datastores(manager, args)
    if datastores is None:
        return 2
    attached_by_path = attachments(manager.content)
    rows = []
    for vol in sorted(volumes(manager.storage, datastores, args.verbose), key=lambda v: (v["datastore"], v["volume"])):
        attached = sorted(attached_by_path.get(vol["path"], []), key=lambda a: a["vm"])
        if args.attached and not attached:
            continue
        attached = [dict(_public(a), flags=attachment_flags(a)) for a in attached]
        rows.append(dict(_public(vol), attachments=attached, flags=volume_flags(attached)))

    if args.json:
        json.dump(rows, sys.stdout, indent=2)
        print()
        return 0

    header = ["VOLUME", "SIZE", "PROVISIONING", "FILE", "VM", "POWER", "HOST", "UNIT", "DISK_MODE", "FS_USED",
              "ON_DATASTORE", "FLAGS"]
    several = len({r["datastore"] for r in rows}) > 1
    if several:
        header.insert(1, "DATASTORE")
    table = []
    for r in rows:
        base = [r["volume"]] + ([r["datastore"]] if several else []) + [f"{r['size_gib']:g}G", r["provisioning"], r["file"]]
        for n, a in enumerate(r["attachments"] or [None]):
            cells = [a["vm"], a["power"], a["host"], str(a["unit"]), a["disk_mode"], _fs_used(a),
                     "-" if a["allocated_gib"] is None else f"{a['allocated_gib']:g}G"] if a else ["-"] * 7
            notes = (r["flags"] if n == 0 else []) + (a["flags"] if a else [])
            table.append((base if n == 0 else [""] * len(base)) + cells + [",".join(notes)])
    _print_table(header, table)
    attached = sum(1 for r in rows if r["attachments"])
    print(f"\n{len(rows)} volumes, {attached} attached, {len(rows) - attached} not attached "
          f"({_datastore_summary(datastores)})")
    return 0


# ----------------------------------------------------------------------------- detach

def _this_vm():
    return os.getenv("VMWARE_HOSTNAME", socket.gethostname())


def _assess(a):
    """(level, text) for detaching attachment `a`: level is ok, warn or block."""
    if a["connection"] != "connected":
        return "warn", (f"the host of VM {a['vm']} is {a['connection']}: vCenter cannot reach it, so the change will "
                        f"probably fail, and the driver cannot tell whether the VM still runs and uses the disk")
    if a["power"] == "poweredOff":
        return "ok", f"VM {a['vm']} is powered off: nothing can be using the disk"
    if a["vm"] == _this_vm():
        name = tools.disks._device_for_unit_strict(a["unit"])
        if name is None:
            return "warn", (f"VM {a['vm']} is this node, but the Linux device for SCSI unit {a['unit']} cannot be "
                            f"identified, so it is unknown whether the volume is mounted")
        in_use = tools.disks._block_device_in_use(name)
        if in_use:
            return "block", (f"the volume is IN USE on this node (/dev/{name} {in_use.replace('_', ' ')}). Detaching "
                             f"it pulls the disk away from a running filesystem: I/O errors in the task and possible "
                             f"data loss. Stop the Nomad allocation that uses it first")
        return "ok", f"VM {a['vm']} is this node and /dev/{name} is not mounted, used as swap or held by LVM"
    return "warn", (f"VM {a['vm']} is {a['power']} and this command cannot look inside it. If the volume is mounted "
                    f"there, detaching it pulls the disk away from a running filesystem: I/O errors in the task and "
                    f"possible data loss. Stop the Nomad allocation that uses it first, or run this command in the "
                    f"plugin allocation on {a['vm']} so it can check")


def _confirm(token, args, verb="detach"):
    """True when the user typed `token` (or passed --yes)."""
    if args.yes:
        return True
    if not sys.stdin.isatty():
        print("error: no terminal to confirm on: run with `nomad alloc exec -i -t ...`, or pass --yes", file=sys.stderr)
        return False
    try:
        answer = input(f"Type '{token}' to {verb}, anything else to cancel: ")
    except EOFError:
        return False
    return answer.strip() == token


def _detach(plan, args, token):
    """Show the plan with its warnings, ask for confirmation, then detach. Returns the exit code."""
    blocked = False
    print("\nThe following disks will be removed from the VM configuration:\n")
    for a in plan:
        level, text = _assess(a)
        a["_level"] = level
        print(f"  {a.get('volume', '?')}  from VM {a['vm']} (unit {a['unit']}, {a['power']}, host {a['host']})")
        print(f"      disk file: {a['path']}")
        prefix = {"ok": "ok:", "warn": "WARNING:", "block": "REFUSED:" if not args.force else "DANGER (--force):"}[level]
        print(f"      {prefix} {text}")
        blocked |= level == "block" and not args.force
    print("""
  - The disk files are kept; nothing is deleted.
  - Nomad is not told: an allocation that claims the volume still claims it (check
    `nomad volume status <volume>`); the next publish attaches it again.
  - Do not run this while Nomad is moving the volume: the plugin does not coordinate with this command.
""")
    if blocked:
        print("Nothing was detached: a disk is in use on this node (see REFUSED above). "
              "Stop the allocation first, or pass --force if you are sure.", file=sys.stderr)
        return 1
    if args.dry_run:
        print("Dry run: nothing was detached.")
        return 0
    if any(a["_level"] != "ok" for a in plan):
        print("Read the WARNINGS above before you continue.\n")
    if not _confirm(token, args):
        print("Cancelled: nothing was detached.")
        return 1
    failed = 0
    for a in plan:
        try:
            tools.disks._remove_disk_device(a["_vm"], a["_device"])
            print(f"detached {a.get('volume', a['path'])} from {a['vm']}")
        except Exception as exc:
            failed += 1
            print(f"FAILED to detach {a.get('volume', a['path'])} from {a['vm']}: {tools.errors.describe(exc)}", file=sys.stderr)
    return 1 if failed else 0


def _find_volume(manager, args):
    """The volume named args.volume, or None after printing why."""
    datastores = _datastores(manager, args)
    if datastores is None:
        return None
    found = [v for v in volumes(manager.storage, datastores, args.verbose) if v["volume"] == args.volume]
    if not found:
        print(f"error: volume '{args.volume}' not found on {_datastore_summary(datastores)}", file=sys.stderr)
        return None
    if len(found) > 1:
        print(f"error: volume '{args.volume}' exists on several datastores "
              f"({', '.join(v['datastore'] for v in found)}); choose one with --datastore", file=sys.stderr)
        return None
    return found[0]


def cmd_detach(manager, args):
    vol = _find_volume(manager, args)
    if vol is None:
        return 2
    attached = [dict(a, volume=vol["volume"]) for a in attachments(manager.content).get(vol["path"], [])]
    if args.vm:
        attached = [a for a in attached if a["vm"] == args.vm]
        if not attached:
            print(f"Volume '{args.volume}' is not attached to VM '{args.vm}'; nothing to do.")
            return 0
    if not attached:
        print(f"Volume '{args.volume}' is not attached to any VM; nothing to do.")
        return 0
    if len(attached) > 1:
        print(f"error: volume '{args.volume}' is attached to several VMs ({', '.join(a['vm'] for a in attached)}); "
              f"choose one with --vm", file=sys.stderr)
        return 2
    return _detach(attached, args, token=args.volume)


def cmd_detach_vm(manager, args):
    attached_by_path = attachments(manager.content)
    plan = [a for path, items in attached_by_path.items() for a in items
            if a["vm"] == args.vm and tools.disks._is_fcd_disk(a["_device"])]
    if not plan:
        known = any(a["vm"] == args.vm for items in attached_by_path.values() for a in items)
        print(f"VM '{args.vm}' has no CSI volumes attached; nothing to do." if known
              else f"error: VM '{args.vm}' not found (or it has no disks)", file=sys.stderr if not known else sys.stdout)
        return 0 if known else 2
    # Volume names: look the disks up on the datastores they live on.
    ds_names = {m.group(1) for a in plan if (m := re.match(r"^\[([^\]]+)\]", a["path"]))}
    datastores = [ds for ds in manager._list_datastores() if ds.name in ds_names]
    names = {v["path"]: v["volume"] for v in volumes(manager.storage, datastores, args.verbose)}
    for a in plan:
        a["volume"] = names.get(a["path"], "?")
    plan.sort(key=lambda a: a["unit"])
    others = {a["path"]: [o["vm"] for o in attached_by_path[a["path"]] if o["vm"] != args.vm] for a in plan}
    for a in plan:
        if others[a["path"]]:
            print(f"note: {a['volume']} is also attached to {', '.join(others[a['path']])}; that attachment is left alone")
    return _detach(plan, args, token=args.vm)


# ----------------------------------------------------------------------------- attach

def _free_scsi_slot(devices):
    """(controller key, unit number) for a new disk on the VM's first SCSI controller, or None."""
    controllers = sorted((d for d in devices if isinstance(d, vim.vm.device.VirtualSCSIController)),
                         key=lambda d: d.busNumber)
    for controller in controllers:
        used = {d.unitNumber for d in devices if d.controllerKey == controller.key}
        free = [u for u in range(16) if u != 7 and u not in used]  # unit 7 is the controller itself
        if free:
            return controller.key, free[0]
    return None


def cmd_attach(manager, args):
    try:
        mode = tools.disks.disk_mode(args.disk_mode)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    vol = _find_volume(manager, args)
    if vol is None:
        return 2
    attached = attachments(manager.content).get(vol["path"], [])
    if any(a["vm"] == args.vm for a in attached):
        print(f"Volume '{args.volume}' is already attached to VM '{args.vm}'; nothing to do.")
        return 0
    if attached:
        print(f"error: volume '{args.volume}' is attached to {', '.join(a['vm'] for a in attached)}. Two VMs writing "
              f"to one disk destroy the filesystem. Detach it there first (csi-volumes detach {args.volume}).",
              file=sys.stderr)
        return 1
    found = [(vm, props) for vm, props in _retrieve(
        manager.content, vim.VirtualMachine,
        ["name", "runtime.powerState", "runtime.connectionState", "config.hardware.device"]).values()
        if props.get("name") == args.vm]
    if len(found) != 1:
        print(f"error: VM '{args.vm}' " + ("not found" if not found else "is not unique"), file=sys.stderr)
        return 2
    vm, props = found[0]
    if str(props.get("runtime.connectionState")) != "connected":
        print(f"error: the host of VM {args.vm} is {props.get('runtime.connectionState')}; vCenter cannot change "
              f"the VM", file=sys.stderr)
        return 1
    slot = _free_scsi_slot(props.get("config.hardware.device") or [])
    if slot is None:
        print(f"error: VM {args.vm} has no SCSI controller with a free unit", file=sys.stderr)
        return 1
    controller_key, unit = slot
    this_node = args.vm == _this_vm()

    print(f"""
The following disk will be added to the VM configuration:

  {vol['volume']}  to VM {args.vm} (unit {unit}, {props.get('runtime.powerState')}, disk mode {mode})
      disk file: {vol['path']}

  WARNING: Nomad does not know about this attachment.
  - A Nomad allocation that needs this volume cannot get it while it is attached here: the
    publish on another node will detach it from {args.vm}, possibly while you are using it.
    Stop or scale down the job that uses the volume first.
  - When the plugin on {args.vm} (re)starts, it detaches volumes that are attached but not
    mounted (DETACH_UNUSED_VOLUMES_ON_START).
  - In the VM it shows up as a new, unmounted SCSI disk. Mount it read-only unless you mean to
    change it, e.g. `mount -o ro <dev> /mnt` (xfs: `-o ro,nouuid`).
  - Detach it again when you are done: csi-volumes detach {vol['volume']} --vm {args.vm}
""")
    if args.dry_run:
        print("Dry run: nothing was attached.")
        return 0
    if not _confirm(vol["volume"], args, verb="attach"):
        print("Cancelled: nothing was attached.")
        return 1

    disk = vim.vm.device.VirtualDisk(
        controllerKey=controller_key, unitNumber=unit,
        backing=vim.vm.device.VirtualDisk.FlatVer2BackingInfo(fileName=vol["path"], diskMode=mode))
    spec = vim.vm.ConfigSpec(deviceChange=[vim.vm.device.VirtualDeviceSpec(
        operation=vim.vm.device.VirtualDeviceSpec.Operation.add, device=disk)])
    try:
        WaitForTask(vm.ReconfigVM_Task(spec=spec))
    except Exception as exc:
        print(f"FAILED to attach {vol['volume']} to {args.vm}: {tools.errors.describe(exc)}", file=sys.stderr)
        return 1
    print(f"attached {vol['volume']} to {args.vm} as SCSI unit {unit}")
    if this_node:
        try:
            tools.disks.rescan_disk(unit)
            name = tools.disks._device_for_unit_strict(unit)
            print(f"on this node it is /dev/{name}" if name else "the Linux device did not show up yet; look at lsblk")
        except Exception as exc:
            print(f"rescan failed ({tools.errors.describe(exc)}); look at lsblk", file=sys.stderr)
    return 0


# ----------------------------------------------------------------------------- cbt-off

def cmd_cbt_off(manager, args):
    vol = _find_volume(manager, args)
    if vol is None:
        return 2
    if not vol["cbt"]:
        print(f"Changed block tracking is already off for volume '{args.volume}'; nothing to do.")
        return 0
    attached = attachments(manager.content).get(vol["path"], [])
    if attached:
        print(f"error: volume '{args.volume}' is attached to {', '.join(a['vm'] for a in attached)}; this command only "
              f"changes the flag of a detached disk, so no VM has the change tracking file open. Detach it first (csi-volumes detach {args.volume}).",
              file=sys.stderr)
        return 1
    print(f"""
Changed block tracking (CBT) will be turned off for:

  {vol['volume']}  ({vol['datastore']}, not attached)
      disk file: {vol['path']}

  - Use this when attaching fails with a CBT error (fcdCbtMismatch, ctk file that cannot be
    opened). The driver also does this itself after such an error.
  - Backup software that relies on CBT for this disk makes a full backup next time. The
    driver's volumes do not need CBT.
  - The disk data is not touched.
""")
    if args.dry_run:
        print("Dry run: nothing was changed.")
        return 0
    if not _confirm(vol["volume"], args, verb="turn CBT off"):
        print("Cancelled: nothing was changed.")
        return 1
    try:
        manager.storage.ClearVStorageObjectControlFlags(
            id=vol["_id"], datastore=vol["_datastore"],
            controlFlags=[vim.vslm.VStorageObjectControlFlag.enableChangedBlockTracking])
    except Exception as exc:
        print(f"FAILED to turn CBT off for {vol['volume']}: {tools.errors.describe(exc)}", file=sys.stderr)
        return 1
    print(f"changed block tracking is off for {vol['volume']}")
    return 0


# ----------------------------------------------------------------------------- main

def main():
    # Warnings (stderr) and the report (stdout) must appear in order, also through nomad alloc exec.
    sys.stdout.reconfigure(line_buffering=True)
    argv = sys.argv[1:]
    if not argv or argv[0] not in COMMANDS + ("-h", "--help"):
        argv = ["list"] + argv
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--datastore", help="datastore to look at (default: VMWARE_DATASTORE)")
    common.add_argument("--all-datastores", action="store_true", help="look at every datastore this account can see")
    common.add_argument("-v", "--verbose", action="store_true", help="also show the driver's INFO logs on stderr")
    danger = argparse.ArgumentParser(add_help=False)
    danger.add_argument("--dry-run", action="store_true", help="show what would be detached, change nothing")
    danger.add_argument("--yes", action="store_true", help="do not ask for confirmation (for scripts)")
    danger.add_argument("--force", action="store_true", help="also detach a disk that is mounted on this node")

    parser = argparse.ArgumentParser(prog="csi-volumes", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command")
    p = sub.add_parser("list", parents=[common], help="show where the volumes are attached (default, read-only)")
    p.add_argument("--attached", action="store_true", help="only show volumes that are attached to a VM")
    p.add_argument("--json", action="store_true", help="JSON output")
    p = sub.add_parser("detach", parents=[common, danger], help="detach one volume from a VM")
    p.add_argument("volume", help="volume name, e.g. loki-ingester[0]")
    p.add_argument("--vm", help="the VM to detach it from (required when it is attached to several VMs)")
    p = sub.add_parser("detach-vm", parents=[common, danger], help="detach every CSI volume from one VM")
    p.add_argument("vm", help="VM name as in vCenter")
    p = sub.add_parser("attach", parents=[common, danger], help="attach a volume to a VM, outside Nomad")
    p.add_argument("volume", help="volume name, e.g. loki-ingester[0]")
    p.add_argument("--vm", required=True, help="the VM to attach it to, e.g. one to inspect the data on")
    p.add_argument("--disk-mode", help="disk mode (default: VOLUME_DISK_MODE or independent_persistent)")
    p = sub.add_parser("cbt-off", parents=[common, danger],
                       help="turn changed block tracking off for a detached volume")
    p.add_argument("volume", help="volume name, e.g. loki-ingester[0]")
    args = parser.parse_args(argv)
    tools.logutil.setup_logging()

    try:
        manager = tools.diskmanager.DiskManager(datastore_name=args.datastore)
    except ValueError as exc:  # unknown datastore
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return {"list": cmd_list, "detach": cmd_detach, "detach-vm": cmd_detach_vm, "attach": cmd_attach,
            "cbt-off": cmd_cbt_off}[args.command](manager, args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        sys.exit(130)
    except tools.errors.VCenterConnectionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
    except vmodl.MethodFault as exc:
        print(f"error: {tools.errors.describe(exc)}", file=sys.stderr)
        sys.exit(1)
