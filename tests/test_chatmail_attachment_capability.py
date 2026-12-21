"""Declared Chatmail attachment capability, real and fake."""

import pytest
from attachment_seam import PHOTO_BYTES, StubContent, make_seam
from conftest import rendered
from medre.core.contracts.adapter import AdapterPermanentError
from medre.core.events.attachments import (
    ATTACHMENT_PAYLOAD_KEY,
    declared_descriptor_from_event_payload,
)

from medre.adapters.chatmail.adapter import CAPABILITIES
from medre.adapters.chatmail.fake import FakeChatmailAdapter

FILE_REF = "sha256:" + "c" * 64


def rendered_file_result():
    return rendered(
        payload={
            "text": "A photo",
            "chat_id": 10,
            ATTACHMENT_PAYLOAD_KEY: {
                "kind": "image",
                "filename": "photo.jpg",
                "mime_type": "image/jpeg",
                "size_bytes": 3,
                "content_ref": FILE_REF,
            },
        },
    )


def test_attachments_capability_is_declared():
    assert CAPABILITIES.attachments is True


async def test_fake_adapter_declares_and_stages_attachments(config, context):
    """The fake drives the real seam staging and records the loaded bytes."""
    ctx, _ = context
    content = StubContent({("event", FILE_REF): PHOTO_BYTES})
    ctx.attachments = make_seam(content=content)
    fake = FakeChatmailAdapter("mail", config)
    await fake.start(ctx)
    try:
        info = await fake.health_check()
        assert info.capabilities.attachments is True
        await fake.deliver(rendered_file_result())
        assert fake.delivered_payloads
        assert fake.delivered_attachments == [("image", "photo.jpg", len(PHOTO_BYTES))]
        assert content.calls == [("event", FILE_REF)]
    finally:
        await fake.stop()


async def test_fake_refuses_attachments_without_the_seam(config, context):
    ctx, _ = context
    fake = FakeChatmailAdapter("mail", config)
    await fake.start(ctx)
    try:
        with pytest.raises(AdapterPermanentError):
            await fake.deliver(rendered_file_result())
        assert not fake.delivered_payloads
        assert not fake.delivered_attachments
    finally:
        await fake.stop()


def test_fake_make_event_builds_file_events(config, context):
    ctx, _ = context
    fake = FakeChatmailAdapter("mail", config)
    event = fake.make_event(
        text="A photo",
        event_kind="message.file",
        attachment=("photo.jpg", "image/jpeg", 3),
    )
    assert event.event_kind == "message.file"
    assert event.payload["body"] == "A photo"
    descriptor = declared_descriptor_from_event_payload(event.payload)
    assert descriptor is not None
    assert descriptor.kind == "file"
    assert descriptor.filename == "photo.jpg"
    assert descriptor.mime_type == "image/jpeg"
    assert descriptor.size_bytes == 3


async def test_fake_bounds_attachment_records(config, context):
    """Delivered attachment records are bounded like the payload history."""
    ctx, _ = context
    content = StubContent()
    ctx.attachments = make_seam(content=content)
    fake = FakeChatmailAdapter("mail", config)
    await fake.start(ctx)
    try:
        for number in range(1, 1002):
            event_id = f"event-{number}"
            content.blobs[(event_id, FILE_REF)] = PHOTO_BYTES + bytes(number % 256)
            await fake.deliver(
                rendered(
                    payload={
                        "text": "A photo",
                        "chat_id": 10,
                        ATTACHMENT_PAYLOAD_KEY: {
                            "kind": "image",
                            "filename": "photo.jpg",
                            "mime_type": "image/jpeg",
                            "size_bytes": len(PHOTO_BYTES) + (number % 256),
                            "content_ref": FILE_REF,
                        },
                    },
                    event_id=event_id,
                )
            )
        assert len(fake.delivered_attachments) == 1000
        assert len(fake.delivered_payloads) == 1000
        # The oldest record dropped with its payload; the newest survived.
        assert fake.delivered_attachments[0][2] == len(PHOTO_BYTES) + 2
        assert fake.delivered_attachments[-1][2] == len(PHOTO_BYTES) + (1001 % 256)
    finally:
        await fake.stop()


def test_fake_make_event_rejects_mismatched_claims(config, context):
    ctx, _ = context
    fake = FakeChatmailAdapter("mail", config)
    with pytest.raises(ValueError):
        fake.make_event(text="hi", event_kind="message.file")
    with pytest.raises(ValueError):
        fake.make_event(
            text="hi",
            event_kind="message.text",
            attachment=("photo.jpg", "image/jpeg", 3),
        )
