/*
nomad volume create csi-volume-demo.html
nomad volume deregister volume-235[0]
*/

type = "csi"
id = "volume-235[0]"
name = "volume-235[0]"

capability {
     access_mode = "multi-node-multi-writer"
     attachment_mode = "file-system"
}

mount_options {
  fs_type     = "xfs"
  mount_flags = ["noatime"]
}

parameters {
  vmware_datastore  = "mydatastore"
  provisioning_type = "eagerZeroedThick"
}

plugin_id = "vcenter-csi"
capacity_min = "5G"
capacity_max = "5G"

secrets {
  name="initial allocation was 5G"
}
