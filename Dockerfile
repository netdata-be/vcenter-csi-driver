ARG BUILD_VERSION

FROM python:3.10-slim-bullseye

RUN pip3 install google-api-python-client grpcio pyvmomi prometheus-client

RUN apt update && apt install -y xfsprogs btrfs-progs && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /entrypoint.py/tools/

COPY *.py /entrypoint.py/
COPY tools/*.py /entrypoint.py/tools/

RUN echo "VERSION = \"${BUILD_VERSION}\"" > /entrypoint.py/VERSION

CMD ["python3", "/entrypoint.py/vcenter-csi-driver.py"]
