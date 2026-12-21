"""Inbound Chatmail media: decode and durable attachment admission.

Media snapshots follow the pinned RPC client's message shape: ``viewType``,
``downloadState``, ``file`` (blob-dir path), ``fileMime``, ``fileBytes``
and ``fileName``. Every test here is SDK-free.
"""

import time

import pytest
from attachment_seam import PHOTO_BYTES, StubContent, make_seam
from conftest import ManualIngressAdapter, NativeSession, media_snapshot, snapshot
from medre.core.events.attachments import (
    AttachmentDescriptorError,
    attachment_descriptor_from_event_payload,
    declared_descriptor_from_event_payload,
)

from medre.adapters.chatmail.codec import MEDIA_VIEW_TYPES


def started(config, ctx, session):
    return ManualIngressAdapter(config, session_factory=lambda _: session)


async def scan_media(config, ctx, session, media, message_id=21):
    """Start the adapter, queue one media message, and scan its chat."""
    adapter = started(config, ctx, session)
    await adapter.start(ctx)
    try:
        session.messages[message_id] = media
        await adapter._scan_chat(10)
        return adapter
    finally:
        await adapter.stop()


def descriptor_of(event):
    return attachment_descriptor_from_event_payload(event.payload)


def declared_of(event):
    return declared_descriptor_from_event_payload(event.payload)


async def test_media_snapshot_decodes_to_file_event(config, context, media_blob):
    ctx, _ = context
    ctx.attachments = make_seam()
    session = NativeSession(config)
    media = media_snapshot(21, file=str(media_blob), fileBytes=len(PHOTO_BYTES))
    await scan_media(config, ctx, session, media)
    call = ctx.admit_inbound.call_args
    event = call.args[0]
    assert event.event_kind == "message.file"
    assert event.payload["body"] == "A photo"
    descriptor = declared_of(event)
    assert descriptor is not None
    assert descriptor.kind == "image"
    assert descriptor.filename == "photo.jpg"
    assert descriptor.mime_type == "image/jpeg"
    assert descriptor.size_bytes == len(PHOTO_BYTES)
    assert call.kwargs["attachment"] is not None


async def test_media_bytes_are_admitted_with_the_declared_descriptor(
    config, context, media_blob
):
    ctx, _ = context
    ctx.attachments = make_seam()
    session = NativeSession(config)
    media = media_snapshot(21, file=str(media_blob), fileBytes=len(PHOTO_BYTES))
    await scan_media(config, ctx, session, media)
    call = ctx.admit_inbound.call_args
    assert call.args[1] in {"live", "recovered"}
    attachment = call.kwargs["attachment"]
    assert attachment.data == PHOTO_BYTES
    assert attachment.declared_size == len(PHOTO_BYTES)


async def test_admitted_media_event_is_ready_for_core_retention(
    config, context, media_blob
):
    """The declared descriptor must parse under core's admission parser."""
    ctx, _ = context
    ctx.attachments = make_seam()
    session = NativeSession(config)
    media = media_snapshot(21, file=str(media_blob))
    await scan_media(config, ctx, session, media)
    event = ctx.admit_inbound.call_args.args[0]
    assert declared_of(event) is not None
    with pytest.raises(AttachmentDescriptorError):
        descriptor_of(event)


async def test_media_without_caption_decodes_with_empty_body(
    config, context, media_blob
):
    ctx, _ = context
    ctx.attachments = make_seam()
    session = NativeSession(config)
    media = media_snapshot(21, file=str(media_blob), text="")
    await scan_media(config, ctx, session, media)
    assert ctx.admit_inbound.call_args.kwargs["attachment"] is not None
    assert ctx.admit_inbound.call_args.args[0].payload["body"] == ""


async def test_viewtype_kinds_map_to_canonical_kinds(config, context, media_blob):
    ctx, _ = context
    ctx.attachments = make_seam()
    cases = {
        "Gif": "image",
        "Sticker": "image",
        "Voice": "audio",
        "Audio": "audio",
        "Video": "video",
        "File": "file",
    }
    message_id = 21
    for view_type, kind in cases.items():
        session = NativeSession(config)
        media = media_snapshot(message_id, file=str(media_blob), viewType=view_type)
        await scan_media(config, ctx, session, media, message_id)
        descriptor = declared_of(ctx.admit_inbound.call_args.args[0])
        assert descriptor is not None and descriptor.kind == kind, view_type
        ctx.admit_inbound.reset_mock()
        message_id += 1


async def test_unknown_viewtypes_still_skip_history(config, context, media_blob):
    ctx, _ = context
    session = NativeSession(config)
    media = media_snapshot(21, file=str(media_blob), viewType="Webxdc")
    adapter = await scan_media(config, ctx, session, media)
    assert not ctx.admit_inbound.called
    assert adapter._cursors[10] == 21


async def test_disabled_policy_admits_policy_disabled_descriptor(
    config, context, media_blob
):
    ctx, _ = context
    ctx.attachments = make_seam(enabled=False)
    session = NativeSession(config)
    media = media_snapshot(21, file=str(media_blob))
    await scan_media(config, ctx, session, media)
    descriptor = descriptor_of(ctx.admit_inbound.call_args.args[0])
    assert descriptor.unavailable_reason == "policy_disabled"
    assert ctx.admit_inbound.call_args.kwargs["attachment"] is None


async def test_missing_seam_admits_policy_disabled_descriptor(
    config, context, media_blob
):
    ctx, _ = context
    ctx.attachments = None
    session = NativeSession(config)
    media = media_snapshot(21, file=str(media_blob))
    await scan_media(config, ctx, session, media)
    descriptor = descriptor_of(ctx.admit_inbound.call_args.args[0])
    assert descriptor.unavailable_reason == "policy_disabled"
    assert ctx.admit_inbound.call_args.kwargs["attachment"] is None


async def test_declared_oversize_is_refused_without_reading(
    config, context, media_blob
):
    ctx, _ = context
    ctx.attachments = make_seam(max_attachment_bytes=8)
    session = NativeSession(config)
    media = media_snapshot(21, file=str(media_blob), fileBytes=999_999)
    await scan_media(config, ctx, session, media)
    descriptor = descriptor_of(ctx.admit_inbound.call_args.args[0])
    assert descriptor.unavailable_reason == "oversized"
    assert ctx.admit_inbound.call_args.kwargs["attachment"] is None


async def test_lying_declared_size_is_caught_by_the_bounded_read(
    config, context, tmp_path
):
    ctx, _ = context
    ctx.attachments = make_seam(max_attachment_bytes=8)
    path = tmp_path / "blobs" / "big.bin"
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_bytes(b"x" * 64)
    session = NativeSession(config)
    media = media_snapshot(21, file=str(path), fileBytes=4)
    await scan_media(config, ctx, session, media)
    descriptor = descriptor_of(ctx.admit_inbound.call_args.args[0])
    assert descriptor.unavailable_reason == "oversized"
    assert ctx.admit_inbound.call_args.kwargs["attachment"] is None


async def test_missing_blob_admits_content_missing_and_advances(config, context):
    ctx, _ = context
    ctx.attachments = make_seam()
    session = NativeSession(config)
    media = media_snapshot(21, file="/nonexistent/blob.jpg")
    adapter = await scan_media(config, ctx, session, media)
    descriptor = descriptor_of(ctx.admit_inbound.call_args.args[0])
    assert descriptor.unavailable_reason == "content_missing"
    assert adapter._cursors[10] == 21


async def test_exhausted_transfer_permits_hold_the_cursor(config, context, media_blob):
    ctx, _ = context
    seam = make_seam()
    ctx.attachments = seam
    session = NativeSession(config)
    adapter = started(config, ctx, session)
    await adapter.start(ctx)
    try:
        session.messages[21] = media_snapshot(21, file=str(media_blob))
        async with seam.permits.acquire():
            with pytest.raises(TimeoutError):
                await adapter._scan_chat(10)
        assert adapter._cursors[10] < 21
        await adapter._scan_chat(10)
        assert ctx.admit_inbound.call_args.kwargs["attachment"] is not None
    finally:
        await adapter.stop()


async def test_media_download_gate_requests_full_message(config, context, media_blob):
    ctx, _ = context
    ctx.attachments = make_seam()
    session = NativeSession(config)
    adapter = started(config, ctx, session)
    await adapter.start(ctx)
    try:
        session.messages[21] = media_snapshot(
            21, file=str(media_blob), downloadState="Available"
        )
        await adapter._scan_chat(10)
        assert ("download_full_message", (1, 21)) in session.calls
        assert not ctx.admit_inbound.called
        assert adapter._cursors[10] < 21
    finally:
        await adapter.stop()


async def test_undecipherable_media_checkpoints_past(config, context):
    ctx, _ = context
    session = NativeSession(config)
    adapter = started(config, ctx, session)
    await adapter.start(ctx)
    try:
        session.messages[21] = media_snapshot(21, downloadState="Undecipherable")
        await adapter._scan_chat(10)
        assert not ctx.admit_inbound.called
        assert adapter._cursors[10] == 21
    finally:
        await adapter.stop()


async def test_text_messages_never_touch_the_attachment_seam(config, context):
    ctx, _ = context
    content = StubContent()
    ctx.attachments = make_seam(content=content)
    session = NativeSession(config)
    adapter = started(config, ctx, session)
    await adapter.start(ctx)
    try:
        session.messages[21] = snapshot(21)
        await adapter._scan_chat(10)
        assert content.calls == []
        assert ctx.admit_inbound.call_args.kwargs["attachment"] is None
    finally:
        await adapter.stop()


async def test_transfer_deadline_bounds_the_native_read(
    config, context, media_blob, monkeypatch
):
    ctx, _ = context
    ctx.attachments = make_seam(timeout=0.05)
    session = NativeSession(config)
    adapter = started(config, ctx, session)

    def slow_read(path, cap):
        time.sleep(1.0)
        return b""

    monkeypatch.setattr(adapter, "_read_attachment_bytes", slow_read)
    await adapter.start(ctx)
    try:
        session.messages[21] = media_snapshot(21, file=str(media_blob))
        with pytest.raises(RuntimeError):
            await adapter._scan_chat(10)
        assert adapter._cursors[10] < 21
    finally:
        await adapter.stop()


async def test_done_media_without_content_facts_admits_malformed_source(
    config, context
):
    ctx, _ = context
    session = NativeSession(config)
    media = media_snapshot(21, file=None, fileBytes=None)
    adapter = await scan_media(config, ctx, session, media)
    descriptor = descriptor_of(ctx.admit_inbound.call_args.args[0])
    assert descriptor.unavailable_reason == "malformed_source"
    assert adapter._cursors[10] == 21


def test_media_view_types_are_pinned_to_the_surveyed_shape():
    assert MEDIA_VIEW_TYPES == {
        "Image": "image",
        "Gif": "image",
        "Sticker": "image",
        "Audio": "audio",
        "Voice": "audio",
        "Video": "video",
        "File": "file",
    }
