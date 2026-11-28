"""Which topics a signed-in person may hear. Flask decides; Pulse only enforces the ticket.

Core grants each person their own ``user:<user_id>`` topic. A feature adds more by
registering a provider, a function ``(user, org_id) -> iterable of topics``, at import time:

    register_topic_provider(hub_topics)

A provider must return only topics for ``org_id`` (the request's tenant) that ``user`` is
allowed to hear; ``tests/test_realtime.py`` holds the shape a provider is tested against.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from uuid import UUID

from app.core.realtime.events import valid_topic
from app.observability import get_logger

logger = get_logger(__name__)

TopicProvider = Callable[[object, UUID], Iterable[str]]
_providers: list[TopicProvider] = []


def user_topic(user_id: UUID | str) -> str:
    return f"user:{user_id}"


def register_topic_provider(provider: TopicProvider) -> None:
    if provider not in _providers:
        _providers.append(provider)


def unregister_topic_provider(provider: TopicProvider) -> None:
    if provider in _providers:
        _providers.remove(provider)


def granted_topics(user, org_id: UUID) -> list[str]:
    """Every topic ``user`` may hear in ``org_id``, own topic first, without duplicates.

    A provider that raises or returns a malformed topic is skipped and logged: one broken
    feature must not take real time away from the rest.
    """
    topics = [user_topic(user.id)]
    for provider in list(_providers):
        try:
            extra = list(provider(user, org_id))
        except Exception:
            logger.exception("realtime_topic_provider_failed", provider=getattr(provider, "__name__", "provider"))
            continue
        for topic in extra:
            if not valid_topic(topic):
                logger.warning("realtime_topic_provider_bad_topic", provider=getattr(provider, "__name__", "provider"))
                continue
            if topic not in topics:
                topics.append(topic)
    return topics
