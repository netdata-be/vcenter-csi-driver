FROM python:3.15.0a5-slim-trixie AS build

RUN apt update && apt install build-essential -y

RUN python -m venv /opt/venv
# Make sure we use the virtualenv:
ENV PATH="/opt/venv/bin:$PATH"

RUN pip3 install google-api-python-client grpcio pyvmomi


FROM python:3.15.0a5-slim-trixie AS run

COPY --from=build /opt/venv /opt/venv

ENV PATH="/opt/venv/bin:$PATH"
RUN mkdir -p /entrypoint.py/tools/
COPY *.py /entrypoint.py/
COPY tools/*.py /entrypoint.py/tools/

CMD ["python3", "/entrypoint.py/vcenter-csi-driver.py"]

