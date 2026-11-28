"""Real time through Pulse (spec .agents/specs/pulse.md, service in services/pulse/).

Flask stays the authority. A feature calls ``publish()`` inside the transaction that
changes something; Postgres delivers the NOTIFY to Pulse only on commit; Pulse sends the
hint to the browsers whose ticket grants the topic; the browser then fetches the real data
from the feature's existing endpoint. Hints carry ids and a cursor, never content.

Core never imports a feature. A feature that wants org-level topics registers a provider
with ``register_topic_provider`` and publishes to those topics itself.
"""

from app.core.realtime.events import CHANNEL, build_payload, publish
from app.core.realtime.topics import register_topic_provider, unregister_topic_provider, user_topic

__all__ = [
    "CHANNEL",
    "build_payload",
    "publish",
    "register_topic_provider",
    "unregister_topic_provider",
    "user_topic",
]
