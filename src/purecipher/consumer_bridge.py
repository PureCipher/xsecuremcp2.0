"""Owner-authenticated upstream MCP connections with explicit tool approval."""

import json
import re
import uuid
from urllib.parse import urlsplit

import httpx2
from jsonschema import validators
from jsonschema.exceptions import SchemaError, ValidationError
from mcp.shared.inbound import (
    MCP_METHOD_HEADER,
    MCP_NAME_HEADER,
    MCP_PROTOCOL_VERSION_HEADER,
    NAME_BEARING_METHODS,
    encode_header_value,
    find_invalid_x_mcp_header,
    mcp_param_headers,
    x_mcp_header_map,
)
from mcp_types import (
    CLIENT_CAPABILITIES_META_KEY,
    CLIENT_INFO_META_KEY,
    PROTOCOL_VERSION_META_KEY,
    UNSUPPORTED_PROTOCOL_VERSION,
)
from mcp_types.version import (
    HANDSHAKE_PROTOCOL_VERSIONS,
    LATEST_HANDSHAKE_VERSION,
    LATEST_MODERN_VERSION,
    MODERN_PROTOCOL_VERSIONS,
)
from referencing import Registry

from fastmcp.server.security.outbound import (
    OutboundRequestError,
    async_secure_outbound_request,
)

PRODUCTS = {
    "ast-grep",
    "clickhouse",
    "desktop-commander",
    "docker-hub",
    "duckduckgo",
    "filesystem",
    "git",
    "kubernetes",
    "markitdown",
    "mongodb",
    "nodejs-sandbox",
    "obsidian",
    "playwright",
    "puppeteer",
    "redis",
    "youtube-transcripts",
}


CLIENT_INFO = {"name": "PureCipherConsumerConnector", "version": "1.0"}


def settings(values):
    endpoint = values.get("MCP_ENDPOINT", "")
    parsed = urlsplit(endpoint)
    token = values.get("MCP_ACCESS_TOKEN", "")
    allowed = {
        x.strip() for x in values.get("MCP_ALLOWED_TOOLS", "").splitlines() if x.strip()
    }
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "Use a public HTTPS MCP endpoint without credentials or query parameters"
        )
    if not token or any(c in token for c in "\r\n"):
        raise ValueError("Enter the access token for your MCP endpoint")
    if (
        not allowed
        or len(allowed) > 100
        or any(not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", x) for x in allowed)
    ):
        raise ValueError("Approve 1–100 upstream tool names, one per line")
    return (
        endpoint,
        {
            "Authorization": "Bearer " + token,
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        allowed,
    )


def decode_message(response, request_id):
    """Return the JSON-RPC reply to a request, or None if there is not one."""
    content_type = response.headers.get("content-type", "")
    try:
        if "text/event-stream" in content_type:
            messages = []
            for event in response.content.decode().replace("\r\n", "\n").split("\n\n"):
                data = "\n".join(
                    line[5:].lstrip()
                    for line in event.splitlines()
                    if line.startswith("data:")
                )
                if data:
                    messages.append(json.loads(data))
        else:
            messages = [json.loads(response.content)]
    except ValueError:
        return None
    return next(
        (
            m
            for m in messages
            if isinstance(m, dict)
            and m.get("id") == request_id
            and m.get("jsonrpc") == "2.0"
        ),
        None,
    )


def decode(response, request_id):
    if response.status_code != 200:
        raise ValueError(
            "Upstream MCP request failed; check endpoint, token and permissions"
        )
    message = decode_message(response, request_id)
    if not message or "error" in message or not isinstance(message.get("result"), dict):
        raise ValueError("Upstream did not return a valid MCP result")
    return message["result"]


class Session:
    """One operation against an upstream, on whichever protocol era it speaks.

    The sessionless 2026-07-28 protocol is tried first. Upstreams that do not
    support it get the ``initialize`` handshake instead.
    """

    def __init__(self, values):
        self.endpoint, self.headers, self.allowed = settings(values)
        self.modern_version = None

    async def send(self, method, params, headers):
        request_id = uuid.uuid4().hex
        response = await async_secure_outbound_request(
            self.endpoint,
            method="POST",
            content=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": params,
                }
            ).encode(),
            headers=headers,
            timeout=20,
            max_response_bytes=2 * 1024 * 1024,
        )
        return response, request_id

    async def send_modern(self, version, method, params, schema=None):
        """Send a self-contained request carrying its own protocol envelope."""
        headers = {
            **self.headers,
            MCP_PROTOCOL_VERSION_HEADER: version,
            MCP_METHOD_HEADER: method,
        }
        if method in NAME_BEARING_METHODS:
            headers[MCP_NAME_HEADER] = encode_header_value(
                params[NAME_BEARING_METHODS[method]]
            )
        if schema is not None:
            headers |= mcp_param_headers(
                x_mcp_header_map(schema), params.get("arguments", {})
            )
        meta = {
            PROTOCOL_VERSION_META_KEY: version,
            CLIENT_INFO_META_KEY: CLIENT_INFO,
            CLIENT_CAPABILITIES_META_KEY: {},
        }
        return await self.send(method, {**params, "_meta": meta}, headers)

    async def rpc(self, method, params=None, *, schema=None):
        params = params or {}
        if self.modern_version:
            response, request_id = await self.send_modern(
                self.modern_version, method, params, schema
            )
        else:
            response, request_id = await self.send(method, params, self.headers)
            session_id = response.headers.get("mcp-session-id")
            if session_id:
                if len(session_id) > 512 or any(
                    ord(c) < 33 or ord(c) > 126 for c in session_id
                ):
                    raise ValueError("Invalid upstream session identifier")
                self.headers["Mcp-Session-Id"] = session_id
        result = decode(response, request_id)
        if result.get("resultType", "complete") != "complete":
            raise ValueError(
                "Upstream tool asked for more input, which this connection "
                "does not support"
            )
        if method == "tools/call" and result.get("isError"):
            raise ValueError(
                "Upstream tool reported an error; check its inputs and permissions"
            )
        return result

    async def discover(self):
        """Return the sessionless version to use, or None to use a handshake."""
        version = LATEST_MODERN_VERSION
        for _ in range(2):
            response, request_id = await self.send_modern(
                version, "server/discover", {}
            )
            # A rejected credential says nothing about the protocol, so do not
            # present it again in another form.
            if response.status_code in {401, 403}:
                decode(response, request_id)
            message = decode_message(response, request_id) or {}
            error = message.get("error")
            if (
                isinstance(error, dict)
                and error.get("code") == UNSUPPORTED_PROTOCOL_VERSION
            ):
                data = error.get("data")
                supported = data.get("supported") if isinstance(data, dict) else None
            else:
                result = message.get("result")
                if response.status_code != 200 or not isinstance(result, dict):
                    return None
                supported = result.get("supportedVersions")
            if not isinstance(supported, list):
                return None
            mutual = [v for v in MODERN_PROTOCOL_VERSIONS if v in supported]
            if mutual and not error:
                return mutual[-1]
            if not mutual or mutual[-1] == version:
                if not any(v in HANDSHAKE_PROTOCOL_VERSIONS for v in supported):
                    raise ValueError(
                        "Upstream does not support a compatible MCP version"
                    )
                return None
            version = mutual[-1]
        return None

    async def __aenter__(self):
        self.modern_version = await self.discover()
        if not self.modern_version:
            await self.handshake()
        return self

    async def handshake(self):
        result = await self.rpc(
            "initialize",
            {
                "protocolVersion": LATEST_HANDSHAKE_VERSION,
                "capabilities": {},
                "clientInfo": CLIENT_INFO,
            },
        )
        version = result.get("protocolVersion", "")
        if not isinstance(version, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}", version
        ):
            raise ValueError("Invalid upstream protocol version")
        self.headers["MCP-Protocol-Version"] = version
        response = await async_secure_outbound_request(
            self.endpoint,
            method="POST",
            content=b'{"jsonrpc":"2.0","method":"notifications/initialized"}',
            headers=self.headers,
            timeout=20,
        )
        if response.status_code not in {200, 202, 204}:
            raise ValueError("Upstream initialization failed")

    async def __aexit__(self, *args):
        if "Mcp-Session-Id" in self.headers:
            try:
                await async_secure_outbound_request(
                    self.endpoint,
                    method="DELETE",
                    content=b"",
                    headers=self.headers,
                    timeout=5,
                )
            except (ValueError, TimeoutError, OutboundRequestError, httpx2.HTTPError):
                pass  # Session cleanup must not hide the operation's result.

    async def tools(self):
        tools, cursor = {}, None
        for _ in range(20):
            response = await self.rpc(
                "tools/list", {"cursor": cursor} if cursor else {}
            )
            entries = response.get("tools", [])
            if not isinstance(entries, list) or len(entries) > 500:
                raise ValueError("Upstream tool catalog is too large")
            for item in entries:
                if not isinstance(item, dict):
                    raise ValueError("Invalid upstream tool descriptor")
                if item.get("name") in self.allowed:
                    schema = item.get("inputSchema")
                    if not isinstance(schema, dict) or len(json.dumps(schema)) > 32000:
                        raise ValueError("Invalid or oversized upstream schema")

                    def check(value, depth=0):
                        if depth > 30:
                            raise ValueError("Upstream schema is too deeply nested")
                        if isinstance(value, dict):
                            for k, v in value.items():
                                if k in {"$ref", "$dynamicRef"} and (
                                    not isinstance(v, str) or not v.startswith("#")
                                ):
                                    raise ValueError(
                                        "External schema references are not allowed"
                                    )
                                check(v, depth + 1)
                        elif isinstance(value, list):
                            for v in value:
                                check(v, depth + 1)

                    check(schema)
                    if self.modern_version and find_invalid_x_mcp_header(schema):
                        raise ValueError(
                            "Upstream returned an invalid header annotation"
                        )
                    try:
                        validators.validator_for(schema).check_schema(schema)
                    except SchemaError:
                        raise ValueError(
                            "Upstream returned an invalid input schema"
                        ) from None
                    tools[item["name"]] = {
                        "name": item["name"],
                        "description": str(item.get("description", ""))[:4000],
                        "inputSchema": schema,
                    }
            if len(json.dumps(tools)) > 256000:
                raise ValueError(
                    "Approved tool definitions exceed the connection limit"
                )
            cursor = response.get("nextCursor")
            if not cursor:
                break
            if not isinstance(cursor, str) or len(cursor) > 4000:
                raise ValueError("Invalid upstream cursor")
        else:
            raise ValueError("Upstream catalog pagination exceeded its limit")
        if set(tools) != self.allowed:
            raise ValueError(
                "One or more approved tool names are absent from the upstream"
            )
        return tools


def seal(registry, item, tools):
    from purecipher.product_connections import cipher

    return (
        cipher(registry)
        .encrypt(
            json.dumps(
                {
                    "owner": item["owner"],
                    "id": item["id"],
                    "product": item["product"],
                    "tools": tools,
                }
            ).encode()
        )
        .decode()
    )


def approved_tools(registry, item):
    from purecipher.product_connections import cipher

    if not item.get("bridge_encrypted"):
        return {}
    payload = json.loads(cipher(registry).decrypt(item["bridge_encrypted"].encode()))
    if (payload["owner"], payload["id"], payload["product"]) != (
        item["owner"],
        item["id"],
        item["product"],
    ):
        raise ValueError("Upstream catalog identity mismatch")
    return payload["tools"]


async def verify(values):
    try:
        async with Session(values) as session:
            return await session.tools()
    except (OutboundRequestError, httpx2.HTTPError):
        raise ValueError("Could not connect to the upstream MCP service") from None


async def call_approved(registry, ctx, tool_name: str, arguments: dict) -> dict:
    """Execute an owner-approved upstream tool with live profile revalidation."""
    if len(json.dumps(arguments)) > 64000:
        raise ValueError("Upstream arguments exceed the connection limit")
    known = approved_tools(registry, registry._workspace.get(ctx["connection_id"]))
    if tool_name not in known:
        raise ValueError("This upstream tool is not approved")
    schema = known[tool_name]["inputSchema"]
    try:
        validators.validator_for(schema)(schema, registry=Registry()).validate(
            arguments
        )
    except (ValidationError, RecursionError):
        raise ValueError(
            "Arguments do not match the approved upstream schema"
        ) from None
    async with Session(ctx["values"]) as session:
        actual = await session.tools()
        if actual != known:
            raise ValueError(
                "Upstream tool definitions changed; verify the connection again"
            )
        from fastmcp.server.dependencies import get_http_headers
        from purecipher.consumer_runtime import digest, runtime_ready
        from purecipher.workspace import allowed_profile_tools

        authorization = get_http_headers(include={"authorization"}).get(
            "authorization", ""
        )
        resolved = (
            registry.authenticate_client_token(authorization[7:].strip())
            if authorization.lower().startswith("bearer ")
            else None
        )
        if not resolved or resolved[0].client_id != ctx["client"].client_id:
            raise ValueError("Client token revoked or client suspended")
        current = registry._workspace.get(ctx["connection_id"])
        profile = registry._workspace.get(ctx["profile_id"])
        allowed = allowed_profile_tools(registry, ctx["profile_id"], resolved[0])
        if (
            not current
            or not profile
            or not runtime_ready(registry, current)
            or current.get("verified_values") != digest(registry, ctx["values"])
            or current["revision"]
            != ctx.get("connection_revision", current["revision"])
            or profile["revision"] != ctx.get("profile_revision", profile["revision"])
            or (ctx.get("tool_name") and ctx["tool_name"] not in allowed)
        ):
            raise ValueError("Connection changed or was disconnected")
        return await session.rpc(
            "tools/call",
            {"name": tool_name, "arguments": arguments},
            schema=schema,
        )


def register(registry):
    from purecipher.consumer_runtime import _ACCESS, access

    registry._consumer_products = registry._consumer_products | PRODUCTS

    def one(product):
        prefix = product.replace("-", "_")

        def context():
            access(product)
            ctx = _ACCESS.get()
            if ctx is None:
                raise ValueError("An assigned profile is required")
            return ctx

        async def list_approved_tools() -> dict:
            """List tool names and input schemas explicitly approved for your upstream connection."""
            ctx = context()
            return {
                "tools": list(
                    approved_tools(
                        registry, registry._workspace.get(ctx["connection_id"])
                    ).values()
                )
            }

        async def call_approved_tool(tool_name: str, arguments: dict) -> dict:
            """Call one approved tool on your own upstream MCP service. Effects depend on that tool and may include writes or execution."""
            return await call_approved(registry, context(), tool_name, arguments)

        for suffix, fn, read in [
            ("list_approved_tools", list_approved_tools, True),
            ("call_approved_tool", call_approved_tool, False),
        ]:
            name = prefix + "_" + suffix
            registry._consumer_tool_products[name] = product
            registry.tool(
                name=name,
                annotations={
                    "readOnlyHint": read,
                    "destructiveHint": not read,
                    "openWorldHint": True,
                },
            )(fn)

    for product in sorted(PRODUCTS):
        one(product)
    from purecipher.consumer_bridge_tools import (
        ConnectedToolIdentityTransform,
        ConnectedToolsProvider,
    )

    registry.add_provider(ConnectedToolsProvider(registry))
    registry.add_transform(ConnectedToolIdentityTransform(registry))
