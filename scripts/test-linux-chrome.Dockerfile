# Use the Web build's lockfile-installed Playwright with the selected Chrome package.
FROM zenptt-web-build
COPY google-chrome.deb /tmp/google-chrome.deb
RUN echo '4d740636b5c96f687798602c5aad6a5a270f44dd02e48db0638ae77aa4867b1b  /tmp/google-chrome.deb' | sha256sum -c - \
    && apt-get update \
    && apt-get install -y --no-install-recommends /tmp/google-chrome.deb libnss3-tools \
    && rm /tmp/google-chrome.deb
USER node
