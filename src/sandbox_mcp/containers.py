import asyncio
import hashlib
import io
import logging
import posixpath
import re
import tarfile
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import docker
import docker.errors
from docker.models.containers import Container
from docker.types import Mount as DockerMount

log = logging.getLogger(__name__)

MANAGED_BY = "sandbox.managed-by"
USER_LABEL = "sandbox.user"
CHAT_LABEL = "sandbox.chat"
WORK = "/work"
OUTPUT_LIMIT = 32 * 1024
VOLUME_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]+")
KEEPALIVE = ["sleep", "infinity"]
FILE_LIMIT = 10 * 1024 * 1024
LINE_LIMIT = 2000


class SandboxError(Exception):
    """A failure the caller should see as a tool error."""


@dataclass(frozen=True)
class Mount:
    volume: str
    path: str
    readonly: bool = True


@dataclass(frozen=True)
class Limits:
    cpus: float
    memory_mib: int


@dataclass(frozen=True)
class Settings:
    image: str
    mounts: tuple[Mount, ...]
    limits: Limits


@dataclass(frozen=True)
class Config:
    default_image: str
    default_limits: Limits
    pids: int
    seccomp: str
    no_new_privileges: bool
    idle_minutes: int
    max_timeout: int
    pull_timeout: int


def with_footer(output: str, status: str, truncated: bool) -> str:
    if truncated:
        status += f", output truncated to last {OUTPUT_LIMIT // 1024} KiB"
    if output and not output.endswith("\n"):
        output += "\n"
    return f"{output}[{status}]"


def resolve(path: str) -> str:
    return posixpath.normpath(posixpath.join(WORK, path))


def decode(data: bytes, path: str) -> str:
    try:
        return data.decode()
    except UnicodeDecodeError:
        raise SandboxError(f"{path} is not UTF-8 text") from None


def sandbox_key(user: str, chat: str) -> str:
    return hashlib.sha256(f"{user}/{chat}".encode()).hexdigest()[:16]


class Sandboxes:
    def __init__(self, client: docker.DockerClient, config: Config) -> None:
        self._client = client
        self._config = config
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_used: dict[str, float] = {}
        # Running commands per container ID, and replaced containers to remove once idle.
        self._active: dict[str, int] = {}
        self._retired: set[str] = set()

    def defaults(self) -> Settings:
        return Settings(self._config.default_image, (), self._config.default_limits)

    async def settings(self, user: str, chat: str) -> Settings:
        key = sandbox_key(user, chat)
        container = await asyncio.to_thread(self._find, key)
        return self._read_settings(container) if container else self.defaults()

    async def volumes(self, user: str) -> list[str]:
        return await asyncio.to_thread(self._user_volumes, user)

    async def create_volume(self, user: str, name: str) -> None:
        if not VOLUME_NAME.fullmatch(name):
            raise SandboxError(
                f"volume name {name!r} needs 2 or more letters, digits, _ . - and must start with a letter or digit"
            )
        await asyncio.to_thread(self._create_volume, user, name)

    async def delete_volume(self, user: str, name: str) -> None:
        await asyncio.to_thread(self._delete_volume, user, name)

    async def run(
        self, user: str, chat: str, command: str, image: str | None, timeout_s: int
    ) -> str:
        timeout_s = max(1, min(timeout_s, self._config.max_timeout))
        async with self._use(user, chat, image) as container:
            return await self._exec(container, command, timeout_s)

    async def read_file(self, user: str, chat: str, path: str, offset: int, limit: int) -> str:
        path = resolve(path)
        async with self._use(user, chat) as container:
            data, _ = await asyncio.to_thread(self._get_file, container, path)
        lines = decode(data, path).splitlines()
        if not lines:
            return f"{path} is empty"
        start = max(offset, 1)
        shown = lines[start - 1 : start - 1 + max(limit, 1)]
        numbered = [f"{start + i:6}\t{line[:LINE_LIMIT]}" for i, line in enumerate(shown)]
        return "\n".join(numbered) + f"\n({len(lines)} lines in total)"

    async def write_file(self, user: str, chat: str, path: str, content: str) -> str:
        path = resolve(path)
        async with self._use(user, chat) as container:
            await asyncio.to_thread(self._put_file, container, path, content.encode(), None)
        return f"wrote {path}"

    async def edit_file(
        self, user: str, chat: str, path: str, old: str, new: str, replace_all: bool
    ) -> str:
        path = resolve(path)
        if not old:
            raise SandboxError("old_string is empty")
        async with self._use(user, chat) as container:
            data, mode = await asyncio.to_thread(self._get_file, container, path)
            text = decode(data, path)
            count = text.count(old)
            if count == 0:
                raise SandboxError(f"old_string not found in {path}")
            if count > 1 and not replace_all:
                raise SandboxError(
                    f"old_string occurs {count} times in {path}; "
                    "add surrounding text to make it unique or set replace_all"
                )
            text = text.replace(old, new)
            await asyncio.to_thread(self._put_file, container, path, text.encode(), mode)
        return f"replaced {count} occurrence{'s' if count > 1 else ''} in {path}"

    @asynccontextmanager
    async def _use(
        self, user: str, chat: str, image: str | None = None
    ) -> AsyncIterator[Container]:
        """Yield the chat's running container, created or replaced as needed. The lock covers
        only that setup; the caller's work runs outside it."""
        key = sandbox_key(user, chat)
        async with self._lock(key):
            container = await asyncio.to_thread(self._find, key)
            settings = self._read_settings(container) if container else self.defaults()
            if image and image != settings.image:
                settings = Settings(image, settings.mounts, settings.limits)
                container = await self._replace(user, chat, key, container, settings)
            elif container is None:
                container = await self._replace(user, chat, key, None, settings)
            if container.status != "running":
                await self._start(container, settings)

            self._active[container.id] = self._active.get(container.id, 0) + 1
            self._last_used[key] = time.monotonic()

        try:
            yield container
        finally:
            self._last_used[key] = time.monotonic()
            await self._release(container)

    async def configure(
        self, user: str, chat: str, mounts: list[Mount], limits: Limits
    ) -> Settings:
        self._check_limits(limits)
        await asyncio.to_thread(self._check_mounts, user, mounts)
        key = sandbox_key(user, chat)
        async with self._lock(key):
            container = await asyncio.to_thread(self._find, key)
            current = self._read_settings(container) if container else None
            image = current.image if current else self._config.default_image
            settings = Settings(image, tuple(mounts), limits)
            if current is not None and current.mounts == settings.mounts:
                await asyncio.to_thread(self._update_limits, container, limits)
            else:
                await self._replace(user, chat, key, container, settings)
            self._last_used[key] = time.monotonic()
            return settings

    async def stop_idle_forever(self) -> None:
        while True:
            await asyncio.sleep(60)
            try:
                await self._stop_idle()
            except Exception:
                log.exception("idle stop failed")

    async def _stop_idle(self) -> None:
        containers = await asyncio.to_thread(
            self._client.containers.list, filters={"label": f"{MANAGED_BY}=sandbox-mcp"}
        )
        now = time.monotonic()
        cutoff = self._config.idle_minutes * 60
        for container in containers:
            if self._active.get(container.id):
                continue
            if "-old-" in container.name:
                await self._retire(container)
                continue
            key = container.name.removeprefix("sbx-")
            last = self._last_used.setdefault(key, now)
            lock = self._lock(key)
            if now - last < cutoff or lock.locked():
                continue
            async with lock:
                log.info("stopping idle sandbox %s", container.name)
                await asyncio.to_thread(container.stop, timeout=5)

    def _lock(self, key: str) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    def _find(self, key: str) -> Container | None:
        try:
            return self._client.containers.get(f"sbx-{key}")
        except docker.errors.NotFound:
            return None

    def _read_settings(self, container: Container) -> Settings:
        config = container.attrs["Config"]
        host = container.attrs["HostConfig"]
        mounts = tuple(
            Mount(m["Source"], m["Target"], bool(m.get("ReadOnly", False)))
            for m in host.get("Mounts") or []
            if m["Target"] != WORK
        )
        limits = Limits(
            cpus=host["NanoCpus"] / 1e9,
            memory_mib=host["Memory"] // (1024 * 1024),
        )
        return Settings(config["Image"], mounts, limits)

    def _update_limits(self, container: Container, limits: Limits) -> None:
        # docker-py's update_container has no NanoCpus, so call the API directly.
        # On create, Docker lets a container swap as much as its memory limit; keep that.
        api = self._client.api
        memory = limits.memory_mib * 1024 * 1024
        data = {
            "NanoCpus": int(limits.cpus * 1e9),
            "Memory": memory,
            "MemorySwap": 2 * memory,
        }
        try:
            api._result(api._post_json(api._url("/containers/{0}/update", container.id), data=data))
        except docker.errors.APIError as error:
            raise SandboxError(f"Docker rejected the limits: {error.explanation}") from None

    def _get_file(self, container: Container, path: str) -> tuple[bytes, int]:
        try:
            stream, stat = container.get_archive(path)
        except docker.errors.NotFound:
            raise SandboxError(f"{path} does not exist") from None
        if stat["mode"] & 0x80000000:
            raise SandboxError(f"{path} is a directory")
        if stat["size"] > FILE_LIMIT:
            raise SandboxError(f"{path} is larger than {FILE_LIMIT // (1024 * 1024)} MiB")
        with tarfile.open(fileobj=io.BytesIO(b"".join(stream))) as tar:
            member = tar.next()
            file = tar.extractfile(member) if member else None
            if file is None:
                raise SandboxError(f"{path} is not a regular file")
            return file.read(), member.mode

    def _put_file(self, container: Container, path: str, data: bytes, mode: int | None) -> None:
        directory, name = posixpath.split(path)
        result = container.exec_run(["mkdir", "-p", directory])
        if result.exit_code != 0:
            raise SandboxError(f"cannot create {directory}: {result.output.decode().strip()}")
        if mode is None:
            try:
                mode = container.get_archive(path)[1]["mode"] & 0o777
            except docker.errors.NotFound:
                mode = 0o644
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(data))
        try:
            container.put_archive(directory, buffer.getvalue())
        except docker.errors.APIError as error:
            raise SandboxError(f"cannot write {path}: {error.explanation}") from None

    def _user_volumes(self, user: str) -> list[str]:
        volumes = self._client.volumes.list(filters={"label": f"{USER_LABEL}={user}"})
        return sorted(v.name for v in volumes if MANAGED_BY not in (v.attrs.get("Labels") or {}))

    def _create_volume(self, user: str, name: str) -> None:
        try:
            self._client.volumes.get(name)
            raise SandboxError(f"volume {name!r} already exists")
        except docker.errors.NotFound:
            self._client.volumes.create(name, labels={USER_LABEL: user})

    def _delete_volume(self, user: str, name: str) -> None:
        if name not in self._user_volumes(user):
            raise SandboxError(f"volume {name!r} is not labeled {USER_LABEL}={user}")
        if self._client.containers.list(all=True, filters={"volume": name}):
            raise SandboxError(f"volume {name!r} is mounted by a sandbox")
        try:
            self._client.volumes.get(name).remove()
        except docker.errors.APIError as error:
            raise SandboxError(f"cannot delete volume {name!r}: {error.explanation}") from None

    def _check_limits(self, limits: Limits) -> None:
        if limits.cpus <= 0 or limits.memory_mib <= 0:
            raise SandboxError("cpus and memory_mib must be above 0")

    def _check_mounts(self, user: str, mounts: list[Mount]) -> None:
        allowed = set(self._user_volumes(user))
        paths: set[str] = set()
        for mount in mounts:
            path = mount.path
            if not posixpath.isabs(path) or posixpath.normpath(path) != path or path == "/":
                raise SandboxError(f"mount path {path!r} must be an absolute, normalized path")
            if path == WORK or path.startswith(WORK + "/"):
                raise SandboxError(f"mount path {path!r} is inside {WORK}")
            if path in paths:
                raise SandboxError(f"mount path {path!r} is used twice")
            if mount.volume not in allowed:
                raise SandboxError(f"volume {mount.volume!r} is not labeled {USER_LABEL}={user}")
            paths.add(path)

    async def _replace(
        self, user: str, chat: str, key: str, old: Container | None, settings: Settings
    ) -> Container:
        """Create the chat's container with new settings, unstarted. Commands still running in
        the old one finish there; it is removed afterwards."""
        await self._pull(settings.image)
        if old is not None:
            await asyncio.to_thread(old.rename, f"sbx-{key}-old-{old.id[:12]}")
        try:
            container = await asyncio.to_thread(self._create, user, chat, key, settings)
        except SandboxError:
            if old is not None:
                await asyncio.to_thread(old.rename, f"sbx-{key}")
            raise
        if old is not None:
            await self._retire(old)
        return container

    async def _start(self, container: Container, settings: Settings) -> None:
        try:
            await asyncio.to_thread(container.start)
        except docker.errors.APIError as error:
            raise SandboxError(
                f"image {settings.image!r} cannot start: {error.explanation}"
            ) from None
        await asyncio.to_thread(container.reload)
        if container.status != "running":
            logs = (await asyncio.to_thread(container.logs, tail=5)).decode(errors="replace")
            raise SandboxError(f"image {settings.image!r} exited at start: {logs.strip()}")

    async def _retire(self, container: Container) -> None:
        if self._active.get(container.id):
            self._retired.add(container.id)
        else:
            await asyncio.to_thread(container.remove, force=True)

    async def _release(self, container: Container) -> None:
        self._active[container.id] -= 1
        if self._active[container.id]:
            return
        del self._active[container.id]
        if container.id in self._retired:
            self._retired.discard(container.id)
            await asyncio.to_thread(container.remove, force=True)

    async def _pull(self, image: str) -> None:
        try:
            await asyncio.to_thread(self._client.images.get, image)
            return
        except docker.errors.ImageNotFound:
            pass
        try:
            await asyncio.wait_for(
                asyncio.to_thread(self._client.images.pull, image),
                self._config.pull_timeout,
            )
        except TimeoutError:
            raise SandboxError(
                f"pulling {image!r} took longer than {self._config.pull_timeout}s"
            ) from None
        except docker.errors.APIError as error:
            raise SandboxError(f"pulling {image!r} failed: {error.explanation}") from None

    def _create(self, user: str, chat: str, key: str, settings: Settings) -> Container:
        labels = {MANAGED_BY: "sandbox-mcp", USER_LABEL: user, CHAT_LABEL: chat}
        work = f"sbx-work-{key}"
        try:
            self._client.volumes.get(work)
        except docker.errors.NotFound:
            self._client.volumes.create(work, labels=labels)

        mounts = [DockerMount(WORK, work, type="volume")]
        mounts += [
            DockerMount(m.path, m.volume, type="volume", read_only=m.readonly)
            for m in settings.mounts
        ]
        security = [f"seccomp={self._config.seccomp}"] if self._config.seccomp != "default" else []
        if self._config.no_new_privileges:
            security.append("no-new-privileges")

        try:
            container = self._client.containers.create(
                settings.image,
                KEEPALIVE,
                name=f"sbx-{key}",
                labels=labels,
                init=True,
                working_dir=WORK,
                mounts=mounts,
                nano_cpus=int(settings.limits.cpus * 1e9),
                mem_limit=settings.limits.memory_mib * 1024 * 1024,
                pids_limit=self._config.pids,
                privileged=False,
                security_opt=security,
            )
        except docker.errors.APIError as error:
            raise SandboxError(f"Docker rejected the settings: {error.explanation}") from None
        return container

    async def _exec(self, container: Container, command: str, timeout_s: int) -> str:
        api = self._client.api
        pid_file = f"/tmp/.sbx-{uuid.uuid4().hex}"
        # A background child is never a process group leader, so setsid starts a new
        # group without forking, and `wait` returns the command's exit code.
        group = """setsid sh -c 'echo $$ > "$0"; exec sh -c "$1"' "$0" "$1" & wait $!"""
        argv = ["sh", "-c", group, pid_file, command]
        exec_id = (await asyncio.to_thread(api.exec_create, container.id, argv, workdir=WORK))["Id"]
        tail: deque[bytes] = deque()
        size = 0
        total = 0

        def collect() -> None:
            nonlocal size, total
            for chunk in api.exec_start(exec_id, stream=True):
                tail.append(chunk)
                size += len(chunk)
                total += len(chunk)
                while size - len(tail[0]) >= OUTPUT_LIMIT:
                    size -= len(tail.popleft())

        reader = asyncio.ensure_future(asyncio.to_thread(collect))
        timed_out = False
        try:
            await asyncio.wait_for(asyncio.shield(reader), timeout_s)
        except TimeoutError:
            timed_out = True
            await self._kill(container, pid_file)
            try:
                await asyncio.wait_for(reader, 10)
            except TimeoutError:
                log.warning("exec output did not end after kill in %s", container.name)

        data = b"".join(tail)[-OUTPUT_LIMIT:]
        output = data.decode(errors="replace")
        truncated = total > len(data)
        await asyncio.to_thread(container.exec_run, ["rm", "-f", pid_file])
        if timed_out:
            return with_footer(output, f"timed out after {timeout_s}s", truncated)

        exit_code = (await asyncio.to_thread(api.exec_inspect, exec_id))["ExitCode"]
        if exit_code in (126, 127) and (
            "executable file not found" in output or "setsid: not found" in output
        ):
            raise SandboxError(f"the sandbox image needs sh and setsid: {output.strip()}")

        return with_footer(output, f"exit {exit_code}", truncated)

    async def _kill(self, container: Container, pid_file: str) -> None:
        kill = f'pid=$(cat "{pid_file}" 2>/dev/null) && kill -KILL -- "-$pid"'
        result = await asyncio.to_thread(container.exec_run, ["sh", "-c", kill])
        if result.exit_code != 0:
            log.warning("process group kill failed in %s, restarting", container.name)
            await asyncio.to_thread(container.restart, timeout=1)
