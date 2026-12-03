"""Show where the CSI volumes are attached according to vCenter (read-only).

Run it inside a plugin allocation, which already has the vCenter credentials:

    nomad alloc exec -task driver <plugin-alloc-id> csi-volumes
    nomad alloc exec -task driver <plugin-alloc-id> csi-volumes --all-datastores --json

Nomad's `nomad volume status` shows which allocation claims a volume; this shows which VM
the disk is really attached to, which can differ (e.g. a VM that went down still has it).
"""
import argparse
import json
import os
import sys

# Only warnings and errors on stderr; the report goes to stdout.
if "-v" not in sys.argv and "--verbose" not in sys.argv:
    os.environ["LOG_LEVEL"] = "WARNING"

from pyVmomi import vim, vmodl  # noqa: E402

import tools.diskmanager  # noqa: E402
import tools.errors  # noqa: E402
import tools.logutil  # noqa: E402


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
    """{disk file path: [attachment dict, ...]} for every virtual disk of every VM."""
    hosts = {moid: props.get("name", moid) for moid, (_, props) in _retrieve(content, vim.HostSystem, ["name"]).items()}
    result = {}
    vms = _retrieve(content, vim.VirtualMachine,
                    ["name", "runtime.powerState", "runtime.connectionState", "runtime.host", "config.hardware.device"])
    for moid, (_, props) in vms.items():
        host = props.get("runtime.host")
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
            })
    return result


def volumes(content, storage, datastores):
    """One dict per FCD on the given datastores."""
    out = []
    for ds in datastores:
        try:
            ids = storage.ListVStorageObject(datastore=ds)
        except Exception as exc:
            print(f"warning: cannot list volumes on datastore {ds.name}: {tools.errors.describe(exc)}", file=sys.stderr)
            continue
        for i in ids:
            try:
                cfg = storage.RetrieveVStorageObject(id=i, datastore=ds).config
            except Exception as exc:
                print(f"warning: cannot read volume {i.id} on {ds.name}: {tools.errors.describe(exc)}", file=sys.stderr)
                continue
            out.append({
                "volume": cfg.name or i.id,
                "datastore": ds.name,
                "size_gib": round((cfg.capacityInMB or 0) / 1024, 1),
                "provisioning": getattr(cfg.backing, "provisioningType", None) or "-",
                "path": cfg.backing.filePath,
            })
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


def main():
    parser = argparse.ArgumentParser(description="Show where the CSI volumes are attached according to vCenter (read-only).")
    parser.add_argument("--datastore", help="datastore to look at (default: VMWARE_DATASTORE)")
    parser.add_argument("--all-datastores", action="store_true", help="look at every datastore this account can see")
    parser.add_argument("--attached", action="store_true", help="only show volumes that are attached to a VM")
    parser.add_argument("--json", action="store_true", help="JSON output")
    parser.add_argument("-v", "--verbose", action="store_true", help="also show the driver's INFO logs on stderr")
    args = parser.parse_args()
    tools.logutil.setup_logging()

    try:
        manager = tools.diskmanager.DiskManager(datastore_name=args.datastore)
    except ValueError as exc:  # unknown datastore
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.all_datastores:
        datastores = manager._list_datastores()
    elif manager.datastore:
        datastores = [manager.datastore]
    else:
        print(f"Datastore '{args.datastore or os.getenv('VMWARE_DATASTORE') or '<unset>'}' not found; "
              f"use --datastore or --all-datastores. Available: {manager._available_datastores_str()}", file=sys.stderr)
        return 2

    attached_by_path = attachments(manager.content)
    rows = []
    for vol in sorted(volumes(manager.content, manager.storage, datastores), key=lambda v: (v["datastore"], v["volume"])):
        attached = sorted(attached_by_path.get(vol["path"], []), key=lambda a: a["vm"])
        if args.attached and not attached:
            continue
        attached = [dict(a, flags=attachment_flags(a)) for a in attached]
        rows.append(dict(vol, attachments=attached, flags=volume_flags(attached)))

    if args.json:
        json.dump(rows, sys.stdout, indent=2)
        print()
        return 0

    header = ["VOLUME", "SIZE", "PROVISIONING", "VM", "POWER", "HOST", "UNIT", "DISK_MODE", "FLAGS"]
    table = []
    for r in rows:
        base = [r["volume"], f"{r['size_gib']:g}G", r["provisioning"]]
        for n, a in enumerate(r["attachments"] or [None]):
            cells = [a["vm"], a["power"], a["host"], str(a["unit"]), a["disk_mode"]] if a else ["-"] * 5
            notes = (r["flags"] if n == 0 else []) + (a["flags"] if a else [])
            table.append((base if n == 0 else ["", "", ""]) + cells + [",".join(notes)])
    if len({r["datastore"] for r in rows}) > 1:
        header.insert(1, "DATASTORE")
        i = 0
        for r in rows:
            for n in range(max(1, len(r["attachments"]))):
                table[i].insert(1, r["datastore"] if n == 0 else "")
                i += 1
    widths = [max(len(str(c)) for c in col) for col in zip(header, *table)] if table else [len(h) for h in header]
    for line in [header] + table:
        print("  ".join(str(c).ljust(w) for c, w in zip(line, widths)).rstrip())
    attached = sum(1 for r in rows if r["attachments"])
    print(f"\n{len(rows)} volumes, {attached} attached, {len(rows) - attached} not attached "
          f"(datastores: {', '.join(sorted({ds.name for ds in datastores}))})")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except tools.errors.VCenterConnectionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
    except vmodl.MethodFault as exc:
        print(f"error: {tools.errors.describe(exc)}", file=sys.stderr)
        sys.exit(1)
