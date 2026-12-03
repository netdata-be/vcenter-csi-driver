# Introduction

This CSI plugin allows you to setup your Nomad cluster so that Nomad clients that are on VMWare hosted virtual machines can use your vcenter connected SAN disks as storage. This plugin will connect the vmdk from your SAN to the server with iSCSI. This is accomplished by using the vmware library pyvmomi to connect to the vCenter and setup disks.

This repository contains a python based implementation of the CSI specification using the VmWare pyvmomi library.

This repository is in direct response to this issue : 

https://github.com/kubernetes-sigs/vsphere-csi-driver/issues/542

This plugin has been tested and developed on Nomad, however it is compatible with the CSI specification so it should also be functional with other clusters. 

# CSI and Figure 8

CSI : https://github.com/container-storage-interface/spec/blob/master/spec.md

In figure 8 : 

```
       +-+  +-+
       |X|  | |
       +++  +^+
        |    |
   Node |    | Node
Publish |    | Unpublish
 Volume |    | Volume
    +---v----+---+
    | PUBLISHED  |
    +------------+

Figure 8: Plugins MAY forego other lifecycle steps by contraindicating
them via the capabilities API. Interactions with the volumes of such
plugins is reduced to `NodePublishVolume` and `NodeUnpublishVolume`
calls.

```

This plugin is based on the minimal set with partially implemented create/delete volumes.


# CSI Feature Coverage

| Area         | CSI feature                                                                               | Status           | Notes                                                                                                         |
|--------------|-------------------------------------------------------------------------------------------|------------------|---------------------------------------------------------------------------------------------------------------|
| Identity     | GetPluginInfo / GetPluginCapabilities / Probe                                             | Implemented      | Advertises the controller service; no topology keys or plugin-level volume-expansion capability.             |
| Controller   | CreateVolume / DeleteVolume                                                               | Implemented      | Provisions and formats vSphere FCDs through `DiskManager`.                                                    |
| Controller   | ControllerPublishVolume / ControllerUnpublishVolume                                       | Partial          | RPCs exist but are no-ops; workflow relies on Node publish/unpublish instead.                                 |
| Controller   | ValidateVolumeCapabilities                                                                | Implemented      | Mount volumes only; accepts single-node writer modes.                                                         |
| Controller   | ListVolumes                                                                               | Implemented      | Returns all FCDs on `VMWARE_DATASTORE` (all datastores when unset); no published node info reported.         |
| Controller   | ControllerExpandVolume                                                                    | Implemented      | Online expansion supported; reports `node_expansion_required=true`.                                           |
| Controller   | Snapshots, clones, capacity reporting, GET_VOLUME, published node tracking, volume condition | Not implemented | No snapshot/clone APIs or capacity/condition reporting.                                                       |
| Node         | NodePublishVolume / NodeUnpublishVolume                                                   | Implemented      | Attaches FCDs to the VM and mounts/unmounts at the target path.                                               |
| Node         | NodeStageVolume / NodeUnstageVolume                                                       | Not implemented  | Single-stage publish workflow only.                                                                           |
| Node         | NodeExpandVolume                                                                          | Implemented      | Rescans the device and grows ext4/xfs/btrfs filesystems.                                                      |
| Node         | NodeGetVolumeStats / VolumeCondition                                                      | Not implemented  | Metrics or condition reporting are not provided.                                                              |
| Node         | NodeGetInfo / NodeGetCapabilities                                                         | Implemented      | Static `node_id` and `max_volumes_per_node`; advertises EXPAND_VOLUME only.                                   |
| Access modes | Multi-node access modes                                                                   | Partial          | `MULTI_NODE_MULTI_WRITER` is supported only when `fs_type` is `xfs`.                                          |
| Topology     | Volume accessibility constraints                                                          | Not implemented  | No topology keys returned by identity or volume creation.                                                     |


# Environment variables

The following 3 variables are needed to configure CSI.

```
CSI_NODE=1
CSI_CONTROLLER=1
CSI_ENDPOINT="unix:/csi/csi.sock"
```

`CSI_NODE` and `CSI_CONTROLLER` default to `1`. Set one to `0`, `false`, `no` or `off` to run only the other service, for example a separate controller job and a node system job. The `server.started` line shows which services run (`services=`).

This variable is needed to run commands such as mount, mkfs and others.

```
PRODUCTION="YES!"
```

Use this variable to allow insecure certificates

```
INSECURE_CERTIFICATE=1
```

Maximum time in seconds the CSI `Probe` (and the `/health` endpoint) waits for vCenter before reporting it as unavailable. Nomad probes the plugin every 30 seconds and gives the whole check 30 seconds (`managerFingerprintInterval` in Nomad's `client/pluginmanager/csimanager/instance.go`; this is not in the Nomad documentation). Keep this value well below that. Defaults to `15`.

```
VCENTER_PROBE_TIMEOUT=15
```

When vCenter becomes unavailable, the driver logs `vcenter.unavailable` as a WARNING. If the outage lasts this many seconds, it logs it again as an ERROR. A short blip that is gone by the next probe therefore never produces an ERROR. Defaults to `60`. Every outage also increments the `csi_driver_vcenter_drops_total` metric.

```
VCENTER_ERROR_AFTER=60
```

After a failed vCenter login (wrong user name or password) the driver does not try to log in again for this many seconds and returns the cached error instead, so it doesn't lock the account. Defaults to `60`.

```
VCENTER_LOGIN_RETRY_INTERVAL=60
```

The driver writes a status line to the log. It shows:
- the vCenter state;
- how often vCenter dropped (`vcenter_drops`);
- the number of successful and failed volume RPCs since the previous status line.

`STATUS_LOG_INTERVAL` sets how often, in seconds, the driver checks whether there is something to report. `0` disables the status line. Defaults to `900` (15 minutes).

A line is only written in two cases:
- something happened since the previous line (volume RPCs, a vCenter drop, or a change of state);
- `STATUS_LOG_IDLE_INTERVAL` seconds have passed without one. That default is `3600` (1 hour), so the line also serves as a heartbeat.

`period` in the line is the time since the previous status line.

vCenter changes are logged immediately as `vcenter.connected`, `vcenter.unavailable` and `vcenter.restored`. The `csi_driver_vcenter_up` metric shows the same state.

```
STATUS_LOG_INTERVAL=900
STATUS_LOG_IDLE_INTERVAL=3600
```

Control logging verbosity with `LOG_LEVEL`. Supported values are standard Python levels (e.g. `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`). If unset, the default is `INFO`. Example:

```
LOG_LEVEL=DEBUG
```

On SIGTERM, SIGINT, SIGHUP or SIGQUIT the driver stops accepting RPCs and gives running ones `SHUTDOWN_GRACE_PERIOD` seconds (default `4`) to finish before it exits. Keep it below the Nomad `kill_timeout` (default 5s), otherwise Nomad kills the driver first.

Why the driver stopped is in the log: `server.stopping` / `server.stopped reason="received SIGTERM" uptime=...` for a signal, `server.failed reason=...` (exit code 1) when it cannot start, e.g. because the socket cannot be created. A SIGKILL (Nomad after `kill_timeout`, the OOM killer) cannot be caught: then the log just ends without a `server.stopped` line, and Nomad shows the exit code (137).

```
SHUTDOWN_GRACE_PERIOD=4
```

By default every line is `time level event key=value ...`, for example `2026-12-03 08:41:58 INFO    server.started version=... endpoint=...`. The event prefix says which part of the driver logged the line. Set `LOG_FORMAT=json` to log one JSON object per line instead (`time`, `level`, `logger`, `event`, `message`). Default: `text`.

```
LOG_FORMAT=json
```

Every log line starts with an event name followed by `key=value` fields:

| Prefix | What |
|---|---|
| `volume.*` | Volume work: `create`, `delete`, `expand`, `publish`, `unpublish`, `grow` and the steps `attach`, `format`, `mount`, `unmount`, `detach`, `unlock`, `release` (removing the disk from a powered-off VM), `cleanup` (detaching unused volumes at start) |
| `rpc.done` | One line per volume RPC with `result=` (gRPC code), `duration=` and on failure `error=`. Failures caused by Nomad's request (`INVALID_ARGUMENT`, `NOT_FOUND`, ...) are WARNING, other failures ERROR |
| `vcenter.*` | vCenter login and session state |
| `datastore.*` | Datastore and datacenter lookups |
| `cmd.*` | Commands run on the node. `cmd.failed` (WARNING) shows the exit code and stderr |
| `csi.*` | Routine calls from Nomad (probe, capabilities, plugin info), mostly at DEBUG |
| `plugin.*`, `server.*`, `status` | Plugin health, start/stop and the periodic status line |

Request dumps (DEBUG) never contain CSI secrets; their values are replaced by `<redacted>`.

Enter your vmcenter credentials here

```
# Name in vmware vcenter
VMWARE_HOSTNAME=node.unique.name

VMWARE_USERNAME="alice"
VMWARE_PASSWORD="password"

#Host with the vmware ip, usually it's where you login to vcenter
VMWARE_HOST="192.168.11.1"
VMWARE_DATASTORE="mystore"
```

You can override the datastore per volume by setting the CSI parameters block:

```
parameters {
  vmware_datastore = "mystore"
  provisioning_type = "lazyZeroedThick"
}
```

`provisioning_type` defaults to the `PROVISIONING_TYPE` environment variable (`lazyZeroedThick` by default) and can be overridden per volume via the parameters block. It only applies when a volume is created; existing volumes keep their type.

| Value | Space on the datastore | Blocks zeroed | Notes |
|---|---|---|---|
| `thin` | grows with the data written | on first write | can overcommit the datastore |
| `lazyZeroedThick` (default, alias `thick`) | reserved at creation | on first write | created instantly |
| `eagerZeroedThick` | reserved at creation | at creation | required for `MULTI_NODE_MULTI_WRITER`; creation can take long without VAAI |

An unknown value is refused with `INVALID_ARGUMENT` before anything is created.

## Disk mode and VM backups

Volumes are attached to the VM as `independent_persistent` disks by default. Independent disks are not part of VM snapshots, so:

- snapshot-based VM backups (Commvault, Veeam, ...) skip the volumes; back up their data in another way if it must be kept;
- reverting a VM snapshot leaves the volumes as they are;
- the backup software never snapshots, hot-adds or locks a volume, so it cannot keep a volume from moving to another node.

`VOLUME_DISK_MODE` sets the mode for the whole plugin. Set `disk_mode` in the volume's parameters to choose it for one volume; it is stored in the volume context when the volume is created:

```
parameters {
  disk_mode = "persistent"   # include this volume in VM snapshots and backups
}
```

| Value | In VM snapshots and backups |
|---|---|
| `independent_persistent` (default, alias `independent`) | no |
| `persistent` | yes |

Multi-writer volumes are always `independent_persistent`. The mode is set when the disk is attached: a volume that is already attached keeps its mode until it is attached again (the allocation moves or restarts), and `volume.attach disk_mode_differs` is logged when they differ.


# Pre-requisites

* Vmware vcenter configured ( with API 6.7 or better )
    * At least 1 SAN connected to the same VMware vcenter
    * User/password with appropriate access to the cluster
    * IPs/Hostnames of vCenter
* Functional Nomad Cluster
    * At least 1 nomad client that is running inside a Vmware virtual machine

## Deploy the CSI plugin

1. Setup your variables in your job csi-nomad-plugin.hcl
2. Run the job

```
nomad run csi-nomad-plugin.hcl
```

Once your job is healthy, the plugin should appear in storage plugins tab.

It takes 1-2 minutes for the plugin to be healthy AFTER your job is healthy. So if you create a volume to quickly it might say creation is not supported.

## Create a volume

1. Setup your variables in csi-volume-demo.hcl
2. Create the volume

```
nomad volume create csi-volume-demo.hcl
```

Note that any volume you add must end with the index number. eg, the volume volume-235 would be set as volume-235 in this file. If you want to have multiple volumes with the same name, just recreate the volume and increment each time ( volume-235[0], volume-235[1], volume-235[2] etc...). In your nomad job, you do not specify the index. If unsure just put [0] ( ie volume-235[0]).

You should see the volume appear in vcenter when this is completed

### Expand a volume

Volumes can be expanded online. Increase the capacity via your scheduler (Nomad/Kubernetes) and the CSI driver will:

1. Grow the First Class Disk in vCenter (only increases are allowed; shrink is rejected).
2. Trigger a SCSI rescan on the node and run the appropriate filesystem grow command (`xfs_growfs` for XFS, `resize2fs` for ext4, `btrfs filesystem resize max` for btrfs).
3. Return the new capacity to the caller.


### Filesystem and mount options

Provide `mount_options` in your CSI volume definition to control formatting and mount behavior. The plugin supports `fs_type` of `ext4`, `xfs`, or `btrfs` and passes `mount_flags` directly to the mount command. Example:

```
mount_options {
  fs_type     = "xfs"
  mount_flags = ["noatime"]
}
```

Multi-node: `MULTI_NODE_MULTI_WRITER` is supported only when the filesystem is `xfs`. Use `fs_type = "xfs"` on any multi-writer volume.

## Register an existing volume

To register an existing vSphere volume, write a volume spec similar to `csi-volume-demo.hcl` and register it with:

```
nomad volume register csi-volume-demo.hcl
```

The plugin will search through all datastores available on the VMware node to locate the volume.

## Use your storage

1. Setup your variables in csi-nomad-demo.hcl
2. Create your job

```
nomad run csi-nomad-demo.hcl
```

## Stop using your storage

1. Stop the job

```
nomad stop vcenter-csi-demo
```

## Delete your storage

1. Delete the volume

```
nomad volume delete volume-235[0]
```

## Remove CSI Plugin

1. Stop the job

```
nomad stop csi-nomad-plugin
```

Plugin seems to stay registered but unhealthy after you remove it, nomad gc doesn't seem to help




## Unregister your storage

This unregisters with nomad, but will not delete the volume in vstorage

```
nomad volume deregister volume-235[0]
```


# Building

Checkout a copy of this repository and run docker build


```
docker build .
```

# Life cycles

Under the hood it's python. I used the code generator gRPC with the official spec for CSI. Nomad and Vmware do most of the work. Here are the 4 implemented methods:

## Create a volume

When Nomad receives a volume creation command, CSI invokes the plugin. The plugin does the following :

1. Finds the virtual machine object that represents itself in vCenter ( assumes hostname is the same as vm name in vcenter )
2. Finds the identified datastore
3. Find if a file with the same name already exists, if it does, abort and use it
4. Creates a new volume ( vmdk ) in vcenter
5. The volume is then attached to the vm running the plugin ( it appears as /dev/sdX )
6. The volume is formatted according to the requested filesystem type (default ext4; xfs and btrfs supported)
7. The volume is detached from the vm and is now waiting and ready.
8. Plugin goes back to sleep

All of this happens transparently when you run 'nomad volume create foo.hcl'. 

Filesystem choice now follows the CSI `mount_options.fs_type` provided by the caller (ext4, xfs, or btrfs). If no value is provided, the plugin falls back to `FS_TYPE` or defaults to ext4. Mount flags from `mount_options.mount_flags` are passed directly to the mount command.

## Publishing a volume

Now that you have a volume that is ready to go, Nomad has to use it. When nomad allocates a job that requires a volume provided by CSI, it'll only allocate to clients with a healthy csi plugin. During the allocation steps, Nomad will call our plugin which will do the following steps : 

1. Finds the virtual machine object that represents itself in vCenter ( assumes hostname is the same as vm name in vcenter )
2. Finds the provided datastore
3. Find volume ( vmdk ) with the correct name in the identified datastore, if file not found hard crash
5. The volume is then attached to the vm running the plugin ( it will appear as /dev/sdX )
6. The volume is mounted to the location CSI provides ( usually a VERY long file system path ) 
7. Plugin goes back to sleep

At this point the volume is now mounted and ready to go. When formatted as ext4 you'll see a `lost+found` folder; xfs volumes will not contain it; btrfs volumes may be empty.

Once attached the plugin has nothing more to do, vcenter will have added the volume to the nomad client's iSCSI and so everything else is high performance access to the iSCSI.

At this point Nomad can continue it's allocation and will download the image ( if it's docker ) and start the job. The driver is idle again.

All of this happens transparently when you 'nomad run job-that-has-a-csi-based-volume.hcl'.

## Unpublishing a volume

When a job ends ( cleanly or not ) we have to detach the volume from the nomad client's iSCSI.

During Nomad's cleanup cycle, near the end, it invokes the CSI plugin indicating the volume is ready to be unmounted. At this point the driver does the following : 

1. Calls umount
2. Sends API request to vmware to detach the disk from the nomad client's iSCSI
3. Volume is back free to be used in your SAN with no iSCSI connections
4. Plugin goes back to sleep

Nomad finishes cleaning up and may do other work. Generally the volumes are removed at the very end of the Nomad cleanup cycle.


All of this happens transparently when you 'nomad stop job-that-had-a-csi-based-volume'.




# Caveats

This job does not detect that a nomad client is running on a vmware vm, if you run the plugin on a client that is not a vmware client, it is likely to simply crash with unexpected messages (like unable to identify virtual machine !).

Nomad jobs are easily managed via nomad web interface, but volumes can only be created/removed from the API

Garbage collection relies on the cluster to handle it. If anything goes wrong on the cluster or in the plugin, you will have rogue disks connected to your clients.


## Overconnected disk

```
Cannot open the disk '/vmfs/volumes/some-uuid/fcd/somedisk.vmdk' or one of the snapshot disks it depends on
```

This can happen if the plugin is not called to disconnect a disk after it was used. Be sure that the plugin is only ever stopped when all volumes in use are stopped. The plugin, being stateless, can be restarted as long as no changes happen to any of your jobs while it's being restarted. IE if all other jobs are healthy and are not changed, you can restart the plugin as much as you want. 


This happens when we try to connect the same disk to two virtual machines. Maybe the disk is still in use on a previous machine 

## A node VM goes down

When a node VM goes down, its volumes stay in that VM's configuration. The driver deals with this in two places.

**When a volume is published on another node.** Before it attaches a (single-writer) volume, the driver looks for other VMs that still have the disk in their configuration:

| Old VM | What the driver does |
|---|---|
| Powered off, host connected | Removes the disk from the old VM (`volume.release`), then attaches it here. Without this, the old VM could not power on any more, because its disk is locked by the new one. |
| Powered on or suspended | Refuses (`FAILED_PRECONDITION`): the old VM may still write to the disk. Stop the allocation on the old node or power that VM off. |
| Host disconnected or not responding | Refuses: the driver cannot tell whether the VM still runs. Bring the host back and power the VM off, or remove the disk from the VM in vCenter (Edit Settings, remove the hard disk, **without** deleting it from the datastore). `ATTACH_WHEN_OWNER_UNREACHABLE=1` attaches anyway; the old VM then cannot power on until the disk is removed from it. |

Multi-writer volumes (`MULTI_NODE_MULTI_WRITER`) are meant to be attached to several VMs and are not checked.

The driver finds the old VM by the disk's file path in the VM configurations (one inventory query), not with the FCD association API. Disks attached by path, as this driver does, are not registered as FCD attachments, so that API does not always see them.

**When the driver starts on a node** (`volume.cleanup`). Volumes that are attached to this VM but not in use on it are detached, e.g. after the VM was down. A disk is only detached when all of these hold:
- it is an FCD (an FCD attachment, or a disk file in the datastore's `fcd/` folder);
- its Linux device is found unambiguously from the SCSI unit number;
- that device has the same size as the disk in vCenter;
- that device (or a partition on it) is not mounted, not used as swap, and not held by LVM or device-mapper.

Otherwise the disk is left alone and the reason is logged. Set `DETACH_UNUSED_VOLUMES_ON_START=0` to turn this off.

```
DETACH_UNUSED_VOLUMES_ON_START=1
ATTACH_WHEN_OWNER_UNREACHABLE=0
```


# Troubleshooting


* Run plugin in type=service instead of type=system mode
    * You can't change service types so create the job with a different name and stop the service
* Watch stderr of the plugin, it will tell you what is happening 99% of the time something fails.

Testing creation of a volume is a good sanity test as it requires a functional setup to connect to the disk and format it.

## Where are the volumes attached?

`nomad volume status <volume>` shows which allocation claims a volume. `csi-volumes` shows which VM the disk is really attached to according to vCenter; the two can differ, e.g. after a VM went down. It runs inside a plugin allocation, which already has the vCenter credentials:

```
nomad alloc exec -task driver <plugin-alloc-id> csi-volumes
```

```
VOLUME            SIZE   PROVISIONING      FILE                                       VM        POWER       HOST    UNIT  DISK_MODE               FS_USED        ON_DATASTORE  FLAGS
barman-backups    3000G  eagerZeroedThick  fcd/0a1b2c3d4e5f60718293a4b5c6d7e8f9.vmdk  nomad-01  poweredOn   esxi-1  5     independent_persistent  1210.4G (40%)  3000G         ATTACHED_TO_SEVERAL_VMS
                                                                                      nomad-04  poweredOff  esxi-2  3     persistent              -              3000G         VM_POWEREDOFF,IN_VM_BACKUPS
loki-ingester[0]  100G   thin              fcd/9f8e7d6c5b4a39281706f5e4d3c2b1a0.vmdk  nomad-01  poweredOn   esxi-1  4     independent_persistent  4.7G (5%)      61.2G
spare             10G    thin              fcd/11223344556677889900aabbccddeeff.vmdk  -         -           -       -     -                       -              -

3 volumes, 2 attached, 1 not attached (mystore)
```

`FILE` is the disk file on the datastore; ESXi errors and the datastore browser show this name, not the volume name. `FS_USED` is what the filesystem in the VM uses, as reported by VMware Tools (open-vm-tools must run in the VM; `-` when the VM is off or Tools does not report it). `ON_DATASTORE` is the space the disk takes on the datastore: the full size for thick disks; for thin disks everything that was ever written, so it stays high after files are deleted unless the filesystem discards freed blocks (`fstrim`, or mount with `discard`). It lists the volumes on `VMWARE_DATASTORE`; `--datastore <name>` picks another one, `--all-datastores` every datastore the account can see. `--attached` hides volumes that are not attached, `--json` gives JSON (with the FCD id). IDs in a datastore's FCD catalog whose disk no longer exists are summarized in one warning per datastore (`-v` lists them). Flags:

| Flag | Meaning |
|---|---|
| `ATTACHED_TO_SEVERAL_VMS` | a single-writer volume is in the configuration of more than one VM |
| `VM_POWEREDOFF`, `VM_SUSPENDED` | the VM it is attached to is not running |
| `HOST_NOTRESPONDING`, `HOST_DISCONNECTED` | the VM's host is not connected to vCenter |
| `IN_VM_BACKUPS` | attached as `persistent`, so VM snapshots and backups include it (see [Disk mode and VM backups](#disk-mode-and-vm-backups)) |

### Detaching by hand

```
nomad alloc exec -i -t -task driver <plugin-alloc-id> csi-volumes detach <volume> [--vm <vm>]
nomad alloc exec -i -t -task driver <plugin-alloc-id> csi-volumes detach-vm <vm>
```

`detach` removes one volume from a VM (`--vm` is required when it is attached to several VMs); `detach-vm` removes every CSI volume (disks in `fcd/`) from one VM and never touches its other disks. Both show what will happen, with a warning per disk, and only continue when you type the volume or VM name (`-i -t` gives `nomad alloc exec` a terminal; `--yes` skips the question for scripts, `--dry-run` only shows the plan).

- A VM that is powered off: safe, nothing can use the disk.
- The VM this plugin allocation runs on: the command checks whether the device is mounted, used as swap or held by LVM, and refuses if it is (`--force` overrides).
- Another running VM: the command cannot look inside it and warns that detaching a mounted volume pulls the disk away from a running filesystem (I/O errors, possible data loss). Stop the allocation first, or run the command in the plugin allocation on that VM.
- The disk files are kept. Nomad is not told: an allocation that claims the volume keeps its claim (`nomad volume status`), and the next publish attaches the volume again. Do not run it while Nomad is moving the volume; the plugin does not coordinate with this command.

### Attaching by hand

```
nomad alloc exec -i -t -task driver <plugin-alloc-id> csi-volumes attach <volume> --vm <vm> [--disk-mode persistent]
```

Attaches a volume to a VM outside Nomad, e.g. to look at its data from another VM. It refuses when the volume is attached elsewhere (detach it there first). Nomad does not know about the attachment: a publish on another node detaches it again, and the plugin on that VM detaches it when it restarts (`DETACH_UNUSED_VOLUMES_ON_START`) if it is not mounted. In the VM it is a new SCSI disk; mount it read-only unless you mean to change it (`mount -o ro`, for xfs `-o ro,nouuid`). Detach it again with `csi-volumes detach` when you are done.

### Turning changed block tracking off

```
nomad alloc exec -i -t -task driver <plugin-alloc-id> csi-volumes cbt-off <volume>
```

For a volume whose attach fails on its change tracking file (`fcdCbtMismatch`, a `-ctk.vmdk` that cannot be opened). Only for a detached volume. The driver does this itself after such an error; backup software that uses CBT makes a full backup of the disk next time.

### As Nomad actions

The read-only commands can be added to the plugin task as [actions](https://developer.hashicorp.com/nomad/docs/job-specification/action):

```hcl
action "volumes" {
  command = "csi-volumes"
  args    = ["list"]
}
```

```
nomad action -job <plugin-job> -group <group> -task driver [-alloc <id>] volumes
```

The commands that change something ask for confirmation and are meant for `nomad alloc exec -i -t`.

Be careful with volume name, any CSI related commands ( create, delete volume ) will have an index ( ie volume-235[0] ), but the nomad jobs will not ( ie volume-235 ).

If you are stuck, please use the issue tracker to log any issues you find.

Include your Nomad Jobs, volume definitions, logs and any output from any of the daemons.



# Contributing

Testing, troubleshooting, contributing code, etc... All help is welcome!

The next big step is to integrate automated testing

If you test this driver, please open an issue in GitHub and included any information you can about your test scenario ( even if everything succeeded ). In the description line add '[Test Results]'. 

If you run into any issues, please open an issue and include whatever information you have available.


# Test Results

This plugin has been tested with Nomad 1.4.3 and vcenter v.7. Testing is still ongoing.

# Upcoming Features / BugFixes
* Add full disk encryption
