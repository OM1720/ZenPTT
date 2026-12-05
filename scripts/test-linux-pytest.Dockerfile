FROM python:3.12-slim@sha256:57cd7c3a7a273101a6485ba99423ee568157882804b1124b4dd04266317710de

COPY requirements.lock /tmp/component.lock
RUN pip install --no-cache-dir --require-hashes -r /tmp/component.lock \
    && pip install --no-cache-dir pytest==9.0.3 pytest-asyncio==1.3.0 pytest-cov==6.2.1 coverage==7.16.2
ENV PYTHONDONTWRITEBYTECODE=1 COVERAGE_FILE=/reports/.coverage-linux
WORKDIR /work
USER 10001
