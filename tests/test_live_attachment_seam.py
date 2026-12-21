"""The live tier's attachment seam stubs: retained identity and load scoping.

The two-profile live harness builds its own attachment seam because core
storage does not sit between the harness's admission and rendering sinks.
These SDK-free pins hold that stub to core's content identity contract.
"""

import pytest
from attachment_seam import PHOTO_BYTES, RetainedContent, StubContent
from medre.core.events.attachments import CONTENT_REF_PATTERN
from medre.core.ingress import AttachmentContentUnavailableError


async def test_retained_content_round_trips_measured_bytes():
    store = RetainedContent()
    content_ref = store.retain("event", PHOTO_BYTES)
    assert CONTENT_REF_PATTERN.fullmatch(content_ref)
    stored = await store.load_for_event("event", content_ref)
    assert stored.content_ref == content_ref
    assert stored.size_bytes == len(PHOTO_BYTES)
    assert stored.data == PHOTO_BYTES


def test_retained_content_identity_is_content_addressed():
    """Equal bytes mint one reference; changed bytes mint another."""
    store = RetainedContent()
    assert store.retain("event-a", PHOTO_BYTES) == store.retain("event-b", PHOTO_BYTES)
    assert store.retain("event-a", PHOTO_BYTES + b"x") != store.retain(
        "event-a", PHOTO_BYTES
    )


async def test_retained_content_scopes_loads_to_the_association():
    store = RetainedContent()
    content_ref = store.retain("event", PHOTO_BYTES)
    for event_id, ref in (
        ("other-event", content_ref),
        ("event", "sha256:" + "0" * 64),
    ):
        with pytest.raises(AttachmentContentUnavailableError) as exc_info:
            await store.load_for_event(event_id, ref)
        assert exc_info.value.reason == "content_missing"


def test_retained_content_keeps_the_stub_load_journal():
    """The live harness shares the offline stub's observation surface."""
    store = RetainedContent()
    content_ref = store.retain("event", PHOTO_BYTES)
    assert isinstance(store, StubContent)
    assert store.blobs == {("event", content_ref): PHOTO_BYTES}
