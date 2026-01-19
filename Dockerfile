ARG BUILD_VERSION

FROM python:3.14.2-alpine

RUN pip3 install google-api-python-client grpcio pyvmomi

RUN apk add --no-cache btrfs-progs xfsprogs 

RUN mkdir -p /entrypoint.py/tools/

COPY *.py /entrypoint.py/
COPY tools/*.py /entrypoint.py/tools/

RUN echo "VERSION = \"${BUILD_VERSION}\"" > /entrypoint.py/VERSION

CMD ["python3", "/entrypoint.py/vcenter-csi-driver.py"]
