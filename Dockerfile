# Stage 1: install the filesystem tools and collect their files.
# xfsprogs and gfs2-utils pull in a second Python, libicu, glib and dbus, only for helper
# scripts the driver never runs (xfs_scrub_all, gfs2_lockcapture, ...). Only the files of
# the other new packages are copied to the final image.
FROM python:3.14-slim-trixie AS fstools
RUN dpkg-query -W -f '${Package}\n' | sort > /tmp/before \
    && apt-get update \
    && apt-get install -y --no-install-recommends e2fsprogs xfsprogs btrfs-progs gfs2-utils \
    && dpkg-query -W -f '${Package}\n' | sort > /tmp/after \
    && comm -13 /tmp/before /tmp/after \
        | grep -vE '^(python3|libpython3|libicu|libglib|libdbus|media-types|libexpat)' > /tmp/packages \
    && mkdir /out \
    && for p in $(cat /tmp/packages); do dpkg -L "$p"; done \
        | grep -vE '^/usr/share/(doc|man|locale|lintian)/' \
        | while read -r f; do if [ -f "$f" ] || [ -L "$f" ]; then cp -a --parents "$f" /out/; fi; done

# Stage 2: the driver.
FROM python:3.14-slim-trixie

# protobuf is needed by the generated csi_pb2.py; google-api-python-client is not used.
# pip itself is not needed at runtime, nor are these stdlib parts.
RUN pip3 install --no-cache-dir grpcio protobuf pyvmomi prometheus-client \
    && pip3 uninstall -y pip setuptools wheel || true \
    && cd /usr/local/lib/python3.14 && rm -rf ensurepip idlelib tkinter turtledemo pydoc_data

# Filesystem tools: ext4 (default), xfs, btrfs and gfs2 (MULTI_NODE_MULTI_WRITER).
COPY --from=fstools /out/ /
RUN ldconfig \
    && for b in mkfs.ext4 resize2fs mkfs.xfs xfs_growfs mkfs.btrfs btrfs mkfs.gfs2 gfs2_grow blkid mount umount; do \
         p=$(command -v $b) || { echo "missing $b"; exit 1; }; \
         if ldd "$p" | grep -q "not found"; then echo "$b misses a library"; ldd "$p"; exit 1; fi; \
       done

RUN mkdir -p /entrypoint.py/tools/

COPY *.py /entrypoint.py/
COPY tools/*.py /entrypoint.py/tools/

# `csi-volumes`: where the volumes are attached according to vCenter (run with nomad alloc exec).
RUN printf '#!/bin/sh\nexec python3 /entrypoint.py/csi-volumes.py "$@"\n' > /usr/local/bin/csi-volumes \
    && chmod 755 /usr/local/bin/csi-volumes

CMD ["python3", "/entrypoint.py/vcenter-csi-driver.py"]
