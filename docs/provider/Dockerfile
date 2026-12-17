# Only the Home Assistant pin enters the build context. Upstream code runs offline.
FROM python:3.14-slim@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e
COPY requirements.txt /tmp/requirements.txt
RUN python -m pip install --no-cache-dir -r /tmp/requirements.txt paho-mqtt==2.1.0 prometheus-client==0.21.0
WORKDIR /review
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/review:/provider
