FROM python:3.12-slim
WORKDIR /app
ADD --checksum=sha256:d12699dc721fe6444fab3df6efd9d888a485a44484ffbee3ef07c3caf82fa2fd \
    https://registry.npmjs.org/@modelcontextprotocol/ext-apps/-/ext-apps-2.0.4.tgz /tmp/ext-apps.tgz
COPY pyproject.toml ./
COPY scripts ./scripts
COPY src ./src
RUN tar -xzf /tmp/ext-apps.tgz -C /tmp package/dist/src/app-with-deps.js \
    && python -I scripts/inline_ext_apps.py src/sandbox_mcp/settings.html /tmp/package/dist/src/app-with-deps.js \
    && rm -r /tmp/ext-apps.tgz /tmp/package \
    && pip install --no-cache-dir .
ENTRYPOINT ["sandbox-mcp"]
