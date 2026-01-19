ARG BUILD_VERSION

FROM python:3.14.2-alpine

RUN pip3 install google-api-python-client grpcio pyvmomi

RUN apk add --no-cache btrfs-progs xfsprogs tini

RUN mkdir -p /entrypoint.py/tools/

COPY *.py /entrypoint/
COPY tools/*.py /entrypoint/tools/

RUN echo "VERSION = \"${BUILD_VERSION}\"" > /entrypoint/VERSION

ENTRYPOINT ["/sbin/tini", "--"]
CMD ["python3", "/entrypoint/vcenter-csi-driver.py"]
