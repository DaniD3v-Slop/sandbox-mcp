from dataclasses import asdict
from importlib.resources import files

from mcp.server.apps import Apps
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, TextContent

from .containers import Limits, Mount, SandboxError, Sandboxes, Settings

SETTINGS_URI = "ui://sandbox/settings"


def build(sandboxes: Sandboxes) -> MCPServer:
    apps = Apps()

    @apps.tool(
        resource_uri=SETTINGS_URI,
        description="Show the user a page to set this chat's sandbox mounts and limits.",
    )
    async def display_sandbox(ctx: Context) -> CallToolResult:
        user, chat = identity(ctx)
        settings = await sandboxes.settings(user, chat)
        return await page_result(user, settings)

    @apps.tool(resource_uri=SETTINGS_URI, visibility=["app"])
    async def configure_sandbox(
        ctx: Context, mounts: list[Mount], limits: Limits
    ) -> CallToolResult:
        user, chat = identity(ctx)
        try:
            settings = await sandboxes.configure(user, chat, mounts, limits)
        except SandboxError as error:
            raise ToolError(str(error)) from None
        return await page_result(user, settings)

    @apps.tool(resource_uri=SETTINGS_URI, visibility=["app"])
    async def create_volume(ctx: Context, name: str) -> CallToolResult:
        user, chat = identity(ctx)
        try:
            await sandboxes.create_volume(user, name)
        except SandboxError as error:
            raise ToolError(str(error)) from None
        return await page_result(user, await sandboxes.settings(user, chat))

    @apps.tool(resource_uri=SETTINGS_URI, visibility=["app"])
    async def delete_volume(ctx: Context, name: str) -> CallToolResult:
        user, chat = identity(ctx)
        try:
            await sandboxes.delete_volume(user, name)
        except SandboxError as error:
            raise ToolError(str(error)) from None
        return await page_result(user, await sandboxes.settings(user, chat))

    async def page_result(user: str, settings: Settings) -> CallToolResult:
        state = {
            "user": user,
            "mounts": [asdict(m) for m in settings.mounts],
            "limits": asdict(settings.limits),
            "volumes": await sandboxes.volumes(user),
        }
        return CallToolResult(
            content=[TextContent(type="text", text="Sandbox settings shown to the user")],
            structured_content=state,
        )

    apps.add_html_resource(
        SETTINGS_URI,
        files(__package__).joinpath("settings.html").read_text(),
        title="Sandbox settings",
    )

    mcp = MCPServer("sandbox", extensions=[apps])

    @mcp.tool(
        structured_output=False,
        description=(
            "Run a shell command with sh -c in this chat's sandbox container. The working "
            "directory /work persists between calls in the same chat. `image` switches the "
            "container image and keeps /work."
        ),
    )
    async def bash(
        ctx: Context, command: str, image: str | None = None, timeout_s: int = 120
    ) -> str:
        user, chat = identity(ctx)
        try:
            return await sandboxes.run(user, chat, command, image, timeout_s)
        except SandboxError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(
        structured_output=False,
        description=(
            "Read a text file from this chat's sandbox. Relative paths are inside /work. Returns "
            "numbered lines starting at `offset` (1-based), at most `limit` lines."
        ),
    )
    async def read_file(ctx: Context, path: str, offset: int = 1, limit: int = 2000) -> str:
        user, chat = identity(ctx)
        try:
            return await sandboxes.read_file(user, chat, path, offset, limit)
        except SandboxError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(
        structured_output=False,
        description=(
            "Write a file in this chat's sandbox, replacing it if it exists and creating parent "
            "directories. Relative paths are inside /work. Prefer edit_file for changes to an "
            "existing file."
        ),
    )
    async def write_file(ctx: Context, path: str, content: str) -> str:
        user, chat = identity(ctx)
        try:
            return await sandboxes.write_file(user, chat, path, content)
        except SandboxError as error:
            raise ToolError(str(error)) from None

    @mcp.tool(
        structured_output=False,
        description=(
            "Replace exact text in a file in this chat's sandbox. `old_string` must occur exactly "
            "once unless `replace_all` is set; include surrounding lines to make it unique. "
            "Relative paths are inside /work."
        ),
    )
    async def edit_file(
        ctx: Context, path: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> str:
        user, chat = identity(ctx)
        try:
            return await sandboxes.edit_file(user, chat, path, old_string, new_string, replace_all)
        except SandboxError as error:
            raise ToolError(str(error)) from None

    return mcp


def identity(ctx: Context) -> tuple[str, str]:
    headers = ctx.headers or {}
    user = headers.get("x-user-id", "").strip()
    chat = headers.get("x-chat-id", "").strip()
    if not user:
        raise ToolError("the request has no X-User-Id header")
    if not chat or chat == "new" or chat.startswith("{{"):
        raise ToolError("this request has no chat ID; start or open a chat first")
    return user, chat
