# Build with an empty context. The upstream code only enters the offline test container.
FROM python:3.14-slim@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e
RUN python -m pip install --no-cache-dir homeassistant==2026.11.1 paho-mqtt==2.1.0 prometheus-client==0.21.0
WORKDIR /review
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/review:/provider
