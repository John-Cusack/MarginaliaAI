"""Permission gates and denied clients for plugin sandboxing."""

from __future__ import annotations

from research_engine_sdk import (
    NetworkPermission as NetworkPerm,
)
from research_engine_sdk import (
    PermissionDenied,
    PluginPermissions,
)


def check_network(permissions: PluginPermissions, url: str, plugin_name: str) -> None:
    """Check if a plugin is allowed to make a network request."""
    if permissions.network == NetworkPerm.none:
        raise PermissionDenied(plugin_name, "network")

    if permissions.network == NetworkPerm.egress and permissions.network_allowlist:
        from urllib.parse import urlparse
        host = urlparse(url).hostname or ""
        if not any(host.endswith(domain) for domain in permissions.network_allowlist):
            raise PermissionDenied(
                plugin_name,
                f"network access to {host} (not in allowlist: {permissions.network_allowlist})",
            )


def check_llm(permissions: PluginPermissions, plugin_name: str) -> None:
    """Check if a plugin is allowed to use LLM."""
    if not permissions.llm:
        raise PermissionDenied(plugin_name, "llm")


def check_subprocess(permissions: PluginPermissions, plugin_name: str) -> None:
    """Check if a plugin is allowed to spawn subprocesses."""
    if not permissions.subprocess:
        raise PermissionDenied(plugin_name, "subprocess")


class DeniedLLMClient:
    """LLM client that always denies access."""

    def __init__(self, plugin_name: str) -> None:
        self._plugin = plugin_name

    async def complete(self, *args, **kwargs):
        raise PermissionDenied(self._plugin, "llm")

    async def structured(self, *args, **kwargs):
        raise PermissionDenied(self._plugin, "llm")


class DeniedHttpClient:
    """HTTP client that always denies access."""

    def __init__(self, plugin_name: str) -> None:
        self._plugin = plugin_name

    async def get(self, *args, **kwargs):
        raise PermissionDenied(self._plugin, "network")

    async def post(self, *args, **kwargs):
        raise PermissionDenied(self._plugin, "network")

    async def close(self) -> None:
        pass


class DeniedIngestionClient:
    """Ingestion client that always denies access."""

    def __init__(self, plugin_name: str) -> None:
        self._plugin = plugin_name

    async def ingest_paths(self, *args, **kwargs):
        raise PermissionDenied(self._plugin, "ingest")

    async def ingest_document(self, *args, **kwargs):
        raise PermissionDenied(self._plugin, "ingest")

    async def ingest_drafts(self, *args, **kwargs):
        raise PermissionDenied(self._plugin, "ingest")

    async def replace_document(self, *args, **kwargs):
        raise PermissionDenied(self._plugin, "ingest")

    async def find_existing(self, *args, **kwargs):
        raise PermissionDenied(self._plugin, "ingest")


class GatedIngestionClient:
    """Ingestion for a plugin granted `ingest`, with replacement fenced in.

    Ingesting adds rows; `replace_document` can delete a document and move
    other people's citations, so a plugin may only replace documents of a
    type it registered itself — the Kindle pack replaces `kindle_book`
    documents, never a Logos resource. The replacement must be of such a type
    too, or a pack could launder a document out of another's ownership.
    """

    def __init__(self, inner, documents, registry, plugin_name: str) -> None:
        self._inner = inner
        self._documents = documents
        self._registry = registry
        self._plugin = plugin_name

    async def ingest_paths(self, *args, **kwargs):
        return await self._inner.ingest_paths(*args, **kwargs)

    async def ingest_document(self, *args, **kwargs):
        return await self._inner.ingest_document(*args, **kwargs)

    async def ingest_drafts(self, *args, **kwargs):
        return await self._inner.ingest_drafts(*args, **kwargs)

    async def find_existing(self, *args, **kwargs):
        return await self._inner.find_existing(*args, **kwargs)

    async def replace_document(self, old_document_id, *args, **kwargs):
        document_type = kwargs.get("document_type")
        old = await self._documents.get(old_document_id)
        if old is not None:
            self._require_owned(old.document_type)
        if document_type is not None:
            self._require_owned(document_type)
        return await self._inner.replace_document(old_document_id, *args, **kwargs)

    def _require_owned(self, document_type: str) -> None:
        owner = self._registry.list_document_types().get(document_type, {}).get("plugin")
        if owner != self._plugin:
            raise PermissionDenied(
                self._plugin,
                f"replace_document on a {document_type!r} document "
                f"(owned by {owner or 'core'})",
            )


class DeniedEdgeClient:
    """Edge client that always denies access (plugin lacks `write`)."""

    def __init__(self, plugin_name: str) -> None:
        self._plugin = plugin_name

    async def create(self, *args, **kwargs):
        raise PermissionDenied(self._plugin, "write")

    async def query(self, *args, **kwargs):
        raise PermissionDenied(self._plugin, "write")


class GatedHttpClient:
    """HTTP client that filters requests against an allowlist."""

    def __init__(self, inner, permissions: PluginPermissions, plugin_name: str) -> None:
        self._inner = inner
        self._permissions = permissions
        self._plugin = plugin_name

    async def get(self, url: str, **kwargs):
        check_network(self._permissions, url, self._plugin)
        return await self._inner.get(url, **kwargs)

    async def post(self, url: str, **kwargs):
        check_network(self._permissions, url, self._plugin)
        return await self._inner.post(url, **kwargs)

    async def close(self) -> None:
        pass
