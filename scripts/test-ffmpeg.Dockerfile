FROM ubuntu:24.04@sha256:4fbb8e6a8395de5a7550b33509421a2bafbc0aab6c06ba2cef9ebffbc7092d90

RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ffmpeg=7:6.1.1-3ubuntu5 python3-venv ca-certificates && rm -rf /var/lib/apt/lists/*
COPY requirements.lock /tmp/headless.lock
RUN python3 -m venv /venv && /venv/bin/pip install --require-hashes -r /tmp/headless.lock \
    && /venv/bin/pip install pytest==9.0.3
ENV PATH="/venv/bin:${PATH}"
USER 10001
