"""Outbound Chatmail attachments: rendering, seam delivery and native handoff."""

import asyncio
import os
from datetime import datetime, timezone

import pytest
from attachment_seam import FILE_REF, PHOTO_BYTES, StubContent, make_seam
from conftest import ManualIngressAdapter, NativeSession, attempt, rendered
from medre.core.contracts.adapter import AdapterPermanentError, AdapterSendError
from medre.core.contracts.delivery import DeferredHandoffCompleted
from medre.core.events.attachments import (
    ATTACHMENT_PAYLOAD_KEY,
    attachment_descriptor_from_event_payload,
)
from medre.core.events.canonical import CanonicalEvent, EventMetadata
from medre.core.rendering.renderer import RenderingContext

from medre.adapters.chatmail.adapter import validate_payload
from medre.adapters.chatmail.renderer import ChatmailRenderer


def _read_staged(path):
    if not os.path.isfile(path):
        raise AssertionError(f"staged file missing: {path}")
    with open(path, "rb") as handle:
        return handle.read()


class RecordingSession(NativeSession):
    """Prove the staged file exists with its full draft during the send."""

    async def call(self, name, *args):
        if name == "send_msg":
            draft = args[2]
            assert await asyncio.to_thread(_read_staged, draft["file"]) == PHOTO_BYTES
            assert draft["filename"] == "photo.jpg"
            assert draft["viewtype"] == "Image"
        return await super().call(name, *args)


def file_event(event_id="event", **payload_updates):
    payload = {
        "body": "A photo",
        ATTACHMENT_PAYLOAD_KEY: {
            "kind": "image",
            "filename": "photo.jpg",
            "mime_type": "image/jpeg",
            "size_bytes": len(PHOTO_BYTES),
            "content_ref": FILE_REF,
        },
        **payload_updates,
    }
    return CanonicalEvent(
        event_id=event_id,
        event_kind="message.file",
        schema_version=1,
        timestamp=datetime(2026, 10, 18, tzinfo=timezone.utc),
        source_adapter="matrix",
        source_transport_id="matrix:contact:alice",
        source_channel_id="!room",
        parent_event_id=None,
        lineage=(),
        relations=(),
        payload=payload,
        metadata=EventMetadata(),
    )


def rendering_context(**updates):
    return RenderingContext(
        delivery_strategy="direct",
        target_adapter="mail",
        target_channel="10",
        target_platform="chatmail",
        **updates,
    )


def rendered_file_result(provenance=None):
    return rendered(
        provenance,
        payload={
            "text": "A photo",
            "chat_id": 10,
            ATTACHMENT_PAYLOAD_KEY: {
                "kind": "image",
                "filename": "photo.jpg",
                "mime_type": "image/jpeg",
                "size_bytes": len(PHOTO_BYTES),
                "content_ref": FILE_REF,
            },
        },
    )


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


async def test_render_file_event_carries_retained_descriptor(config):
    renderer = ChatmailRenderer({"mail": config})
    result = await renderer.render(file_event(), rendering_context())
    descriptor = attachment_descriptor_from_event_payload(result.payload)
    assert descriptor is not None and descriptor.retained
    assert descriptor.content_ref == FILE_REF
    assert result.payload["text"] == "A photo"
    assert result.payload["chat_id"] == 10


async def test_render_file_event_refuses_unavailable_content(config):
    renderer = ChatmailRenderer({"mail": config})
    with pytest.raises(ValueError):
        await renderer.render(
            file_event(
                **{
                    ATTACHMENT_PAYLOAD_KEY: {
                        "kind": "image",
                        "unavailable_reason": "content_missing",
                    }
                }
            ),
            rendering_context(),
        )


async def test_render_empty_caption_keeps_attachment(config):
    renderer = ChatmailRenderer({"mail": config})
    result = await renderer.render(file_event(body=""), rendering_context())
    descriptor = attachment_descriptor_from_event_payload(result.payload)
    assert descriptor is not None and descriptor.retained
    assert result.payload["text"] == ""


async def test_render_file_event_honors_text_budget(config):
    renderer = ChatmailRenderer({"mail": config})
    with pytest.raises(ValueError):
        await renderer.render(file_event(), rendering_context(max_text_bytes=1))


# ---------------------------------------------------------------------------
# Rendered-payload validation
# ---------------------------------------------------------------------------


async def test_validate_accepts_attachment_payloads(config):
    conversation, text, override, reply_ref, reply_fallback, descriptor = (
        validate_payload(rendered_file_result(), config)
    )
    assert conversation == 10
    assert descriptor is not None and descriptor.retained


async def test_validate_rejects_unavailable_attachment(config):
    result = rendered_file_result()
    result.payload[ATTACHMENT_PAYLOAD_KEY] = {
        "kind": "image",
        "unavailable_reason": "content_missing",
    }
    with pytest.raises(AdapterPermanentError):
        validate_payload(result, config)


# ---------------------------------------------------------------------------
# Seam delivery into the durable queue
# ---------------------------------------------------------------------------


async def test_deliver_stages_retained_bytes_through_the_seam(config, context):
    ctx, _ = context
    content = StubContent({("event", FILE_REF): PHOTO_BYTES})
    ctx.attachments = make_seam(content=content)
    session = NativeSession(config)
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    try:
        result = rendered_file_result(attempt())
        await adapter.deliver(result)
        assert content.calls == [(result.event_id, FILE_REF)]
        rows = adapter.journal.rows()
        assert rows and rows[0]["file_data"] == PHOTO_BYTES
        assert rows[0]["file_name"] == "photo.jpg"
        assert rows[0]["file_mime"] == "image/jpeg"
        assert rows[0]["status"] == "queued"
    finally:
        await adapter.stop()


async def test_deliver_releases_the_transfer_permit(config, context):
    ctx, _ = context
    content = StubContent({("event", FILE_REF): PHOTO_BYTES})
    seam = make_seam(content=content)
    ctx.attachments = seam
    session = NativeSession(config)
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    try:
        await adapter.deliver(rendered_file_result(attempt()))
        # The single permit must be free again for the next transfer.
        async with seam.permits.acquire():
            pass
    finally:
        await adapter.stop()


async def test_deliver_requires_seam_for_attachments(config, context):
    ctx, _ = context
    ctx.attachments = None
    session = NativeSession(config)
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    try:
        with pytest.raises(AdapterPermanentError):
            await adapter.deliver(rendered_file_result(attempt()))
    finally:
        await adapter.stop()


async def test_deliver_refuses_disabled_policy(config, context):
    ctx, _ = context
    ctx.attachments = make_seam(enabled=False)
    session = NativeSession(config)
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    try:
        with pytest.raises(AdapterPermanentError):
            await adapter.deliver(rendered_file_result(attempt()))
    finally:
        await adapter.stop()


async def test_deliver_maps_missing_content_to_permanent_error(config, context):
    ctx, _ = context
    ctx.attachments = make_seam(content=StubContent())
    session = NativeSession(config)
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    try:
        with pytest.raises(AdapterPermanentError):
            await adapter.deliver(rendered_file_result(attempt()))
    finally:
        await adapter.stop()


async def test_deliver_maps_permit_exhaustion_to_transient_error(config, context):
    ctx, _ = context
    seam = make_seam()
    ctx.attachments = seam
    session = NativeSession(config)
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    try:
        async with seam.permits.acquire():
            with pytest.raises(AdapterSendError) as excinfo:
                await adapter.deliver(rendered_file_result(attempt()))
            assert excinfo.value.transient
    finally:
        await adapter.stop()


# ---------------------------------------------------------------------------
# Native handoff and feedback
# ---------------------------------------------------------------------------


async def test_flush_sends_the_staged_file_and_cleans_up(config, context):
    ctx, _ = context
    content = StubContent({("event", FILE_REF): PHOTO_BYTES})
    ctx.attachments = make_seam(content=content)
    session = RecordingSession(config)
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    try:
        await adapter.deliver(rendered_file_result(attempt()))
        await adapter._flush()
        assert session.sent and session.sent[0][2]["file"]
        assert not any(
            entry.name.startswith("chatmail-send-")
            for entry in os.scandir(config.state_dir)
        )
        assert adapter.journal.rows()[0]["status"] == "pending"
    finally:
        await adapter.stop()


async def test_flush_feedback_completes_a_delivered_attachment(config, context):
    ctx, _ = context
    content = StubContent({("event", FILE_REF): PHOTO_BYTES})
    ctx.attachments = make_seam(content=content)
    session = RecordingSession(config)
    session.sent_state = 26
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    try:
        await adapter.deliver(rendered_file_result(attempt()))
        await adapter._flush()
        await adapter._flush()
        feedback = ctx.report_delivery_feedback.call_args.args[0]
        assert isinstance(feedback, DeferredHandoffCompleted)
        assert not adapter.journal.rows()
    finally:
        await adapter.stop()


async def test_native_session_send_msg_records_file_drafts(config):
    session = NativeSession(config)
    draft = {"text": "see attachment", "file": "/tmp/staged.jpg"}
    key = await session.call("send_msg", 1, 10, draft)
    assert session.sent[0][2] == draft
    assert key > 9
