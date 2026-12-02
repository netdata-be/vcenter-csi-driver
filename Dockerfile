FROM python:3.14-slim-trixie

# protobuf is needed by the generated csi_pb2.py; google-api-python-client is not used.
# pip itself is not needed at runtime.
RUN pip3 install --no-cache-dir grpcio protobuf pyvmomi prometheus-client \
    && pip3 uninstall -y pip setuptools wheel || true

# Filesystem tools: ext4 (default), xfs, btrfs and gfs2 (MULTI_NODE_MULTI_WRITER)
RUN apt-get update \
    && apt-get install -y --no-install-recommends e2fsprogs xfsprogs btrfs-progs gfs2-utils \
    && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /entrypoint.py/tools/

COPY *.py /entrypoint.py/
COPY tools/*.py /entrypoint.py/tools/

CMD ["python3", "/entrypoint.py/vcenter-csi-driver.py"]
