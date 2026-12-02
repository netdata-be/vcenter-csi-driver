FROM python:3.14-slim-trixie

# protobuf is needed by the generated csi_pb2.py; google-api-python-client is not used
RUN pip3 install --no-cache-dir grpcio protobuf pyvmomi prometheus-client

RUN apt-get update \
    && apt-get install -y --no-install-recommends xfsprogs btrfs-progs \
    && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /entrypoint.py/tools/

COPY *.py /entrypoint.py/
COPY tools/*.py /entrypoint.py/tools/

CMD ["python3", "/entrypoint.py/vcenter-csi-driver.py"]
