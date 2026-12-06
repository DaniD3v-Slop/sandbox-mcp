# Python tooling runs in throwaway containers, never on the host.

python := "docker.io/library/python:3.12-slim"
ruff := "ruff==0.17.6"
image := "localhost/slop-evaluate-sandbox-mcp"

lint:
    podman run --rm -v {{justfile_directory()}}:/src:ro,Z -w /src {{python}} sh -c 'pip install -q --root-user-action ignore --disable-pip-version-check {{ruff}} && ruff format --no-cache --check src && ruff check --no-cache src'

fmt:
    podman run --rm -v {{justfile_directory()}}:/src:Z -w /src {{python}} sh -c 'pip install -q --root-user-action ignore --disable-pip-version-check {{ruff}} && ruff format --no-cache src'

container tag=image:
    podman build -t {{tag}} .

# A sandbox daemon (Docker in Docker) and the server at http://127.0.0.1:18000/mcp with the token `test-token`.
# Requests need `Host: sandbox-mcp:8000`, `X-User-Id` and `X-Chat-Id`.
local: container
    podman network exists slop-evaluate-sbx || podman network create slop-evaluate-sbx
    podman start slop-evaluate-sbx-dind 2>/dev/null || podman run -d --name slop-evaluate-sbx-dind --privileged --network slop-evaluate-sbx -e DOCKER_TLS_CERTDIR= -v slop-evaluate-sbx-sock:/var/run docker.io/library/docker:dind
    podman rm -f slop-evaluate-sbx-mcp
    podman run -d --name slop-evaluate-sbx-mcp --network slop-evaluate-sbx -v slop-evaluate-sbx-sock:/var/run -p 127.0.0.1:18000:8000 -e SANDBOX_MCP_TOKEN=test-token -e SANDBOX_DEFAULT_IMAGE=debian:stable-slim {{image}}

# Removes the local server, the sandbox daemon and everything the sandboxes stored.
local-clean:
    podman rm -f slop-evaluate-sbx-mcp slop-evaluate-sbx-dind
    podman volume rm -f slop-evaluate-sbx-sock
    podman network rm -f slop-evaluate-sbx
