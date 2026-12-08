"""``docs``: one concept's full document, or one operation's documentation."""

from __future__ import annotations

import json
import re
from typing import Any

from bize_mcp.catalogue import Operation
from bize_mcp.errors import ToolFailureError
from bize_mcp.knowledge import Topic
from bize_mcp.shaping import MAX_RESULT_BYTES, clip
from bize_mcp.tools.base import Tool, ToolContext
from bize_mcp.validation import schema

# One text field (a topic's Markdown, a description). The whole result is held under MAX_RESULT_BYTES too.
MAX_DOC_TEXT = 12_000
SCHEMA_OMITTED = (
    "The full response schema is over the 32 KB result limit. Use response_fields and compact_shape, "
    "and select the nested fields you need."
)

DESCRIPTION = (
    "Read the full document for one business concept (topic, e.g. inventory.availability) or an operation "
    "guide with parameters, response fields, the compact_shape execute returns by default, related "
    "operations and an example. Set include_response_schema to true for the full response schema, including "
    "nested fields for select. Give exactly one of topic "
    "or operation_id, both taken from discover. Read the "
    "concept before answering questions about stock, batches, costs or compliance: it says what to "
    "assume and what not to."
)

INPUT = schema(
    {
        "topic": {
            "type": "string",
            "maxLength": 120,
            "description": "A topic from discover, e.g. inventory.availability.",
        },
        "operation_id": {"type": "string", "maxLength": 120, "description": "An operation_id from discover."},
        "include_response_schema": {
            "type": "boolean",
            "default": False,
            "description": "For operation docs, include the full response JSON Schema.",
        },
    }
)


def _operation_doc(op: Operation, allowed: dict[str, Operation], topics: set[str]) -> dict[str, Any]:
    return {
        "operation_id": op.operation_id,
        "summary": op.summary,
        "description": op.description,
        "method": op.method,
        "domain": op.domain,
        "kind": op.kind,
        "permission": op.permissions[0] if len(op.permissions) == 1 else list(op.permissions),
        "parameters": [
            {"name": p.name, "in": p.where, "required": p.required, "schema": p.schema, "description": p.description}
            for p in op.params
        ],
        "outside_text": None
        if op.outside_text is None
        else [{"path": path, "origin": origin} for path, origin in op.outside_text],
        # What execute returns unless a call sets full: true (design review M3); null means every field.
        "compact_shape": (op.raw.get("x-bize") or {}).get("compact") if op.compact is not None else None,
        "concepts": list(op.concepts),
        "concept_topics": [c for c in op.concepts if c in topics],
        "related_operations": [r for r in op.related_operations if r in allowed],
        "example": op.example,
    }


_OPERATION_FRONTMATTER = re.compile(r"^related_operations:[^\n]*(?:\n[ \t]+- [^\n]*)*", re.MULTILINE)
_CODE_SPAN = re.compile(r"`([a-z][a-z0-9_]+)`")


def _topic_markdown(topic: Topic, related: list[str]) -> str:
    unavailable = set(topic.related_operations).difference(related)
    if not unavailable:
        return topic.markdown
    lines = topic.markdown.splitlines()
    end = next(index for index, line in enumerate(lines[1:], 1) if line.strip() == "---")
    header = _OPERATION_FRONTMATTER.sub("related_operations: [" + ", ".join(related) + "]", "\n".join(lines[:end]))
    body = _CODE_SPAN.sub(
        lambda match: "an unavailable operation" if match[1] in unavailable else match[0],
        topic.body,
    )
    return f"{header}\n---\n\n{body}"


async def run(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    topic_name, operation_id = args.get("topic"), args.get("operation_id")
    if bool(topic_name) == bool(operation_id):
        raise ToolFailureError("Give exactly one of topic or operation_id.", kind="invalid_input")
    allowed = await ctx.operations()
    features = ctx.identity.features
    if topic_name:
        topic = ctx.knowledge.get(topic_name, features)
        if topic is None:
            raise ToolFailureError("Not found", kind="not_found")
        related = [op for op in topic.related_operations if op in allowed]
        return clip(
            {
                "topic": topic.topic,
                "title": topic.title,
                "domain": topic.domain,
                "summary": topic.summary,
                "related_topics": [t for t in topic.related_topics if ctx.knowledge.get(t, features)],
                "related_operations": related,
                "features": list(topic.features),
                "markdown": _topic_markdown(topic, related),
            },
            MAX_DOC_TEXT,
        )
    op = allowed.get(operation_id)
    if op is None:
        raise ToolFailureError("Not found", kind="not_found")
    document = _operation_doc(op, allowed, set(ctx.knowledge.topics))
    fields = list((op.response_schema or {}).get("properties", {}))
    if args.get("include_response_schema", False):
        document["response_schema"] = op.response_schema
        if _size(clip(document, MAX_DOC_TEXT)) > MAX_RESULT_BYTES:
            document["response_schema"] = None
            document["response_schema_omitted"] = SCHEMA_OMITTED
            document["response_fields"] = fields
    else:
        document["response_fields"] = fields
    return clip(document, MAX_DOC_TEXT)


def _size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":")))


DOCS = Tool("docs", DESCRIPTION, INPUT, run)
