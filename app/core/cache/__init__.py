"""be-cache: tenant-safe, generation-keyed read-through caching. Spec: .agents/specs/be-cache.md.

Use ``@cached`` (``app.core.cache.cached``); never talk to Valkey directly. Operations:
docs/be-cache.md. CI's dependency audit: scripts/cache_graph.py.
"""

from app.core.cache.readthrough import (
    REGISTRY,
    CachePermissionError,
    NestedCacheError,
    UntrustedTenantError,
    cached,
)

__all__ = ["REGISTRY", "CachePermissionError", "NestedCacheError", "UntrustedTenantError", "cached"]
