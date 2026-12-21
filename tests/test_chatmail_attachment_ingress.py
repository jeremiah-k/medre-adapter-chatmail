"""Inbound Chatmail media: decode and durable attachment admission.

Media snapshots follow the pinned RPC client's message shape: ``viewType``,
``downloadState``, ``file`` (blob-dir path), ``fileMime``, ``fileBytes``
and ``fileName``. Every test here is SDK-free.
"""

import asyncio
import threading
import time

import pytest
from attachment_seam import PHOTO_BYTES, StubContent, make_seam
from conftest import ManualIngressAdapter, NativeSession, media_snapshot, snapshot
from medre.core.events.attachments import (
    AttachmentDescriptorError,
    attachment_descriptor_from_event_payload,
    declared_descriptor_from_event_payload,
)
from medre.core.ingress import AttachmentTransferPermitTimeoutError

from medre.adapters.chatmail.adapter import DOWNLOAD_ATTEMPT_BUDGET, ChatmailAdapter
from medre.adapters.chatmail.codec import MEDIA_VIEW_TYPES
from medre.adapters.chatmail.session import RpcCallError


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
    config, context, media_blob, monkeypatch
):
    ctx, _ = context
    ctx.attachments = make_seam(max_attachment_bytes=8)
    session = NativeSession(config)
    media = media_snapshot(21, file=str(media_blob), fileBytes=999_999)
    reads: list[object] = []

    def spy_read(self, path, cap):
        reads.append(path)
        return None

    monkeypatch.setattr(ChatmailAdapter, "_read_attachment_bytes", spy_read)
    await scan_media(config, ctx, session, media)
    descriptor = descriptor_of(ctx.admit_inbound.call_args.args[0])
    assert descriptor.unavailable_reason == "oversized"
    assert ctx.admit_inbound.call_args.kwargs["attachment"] is None
    assert not reads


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


async def test_rejected_available_download_consumes_the_budget(
    config, context, media_blob, monkeypatch
):
    """Native rejecting an Available item must exhaust the budget too."""
    import medre.adapters.chatmail.adapter as boundary

    clock = [100.0]
    monkeypatch.setattr(boundary, "monotonic", lambda: clock[0])
    ctx, _ = context
    ctx.attachments = make_seam()
    session = NativeSession(config)
    real_call = session.call

    async def rejecting_call(name, *args):
        if name == "download_full_message":
            session.calls.append((name, args))
            raise RpcCallError("Chatmail download was rejected by native")
        return await real_call(name, *args)

    monkeypatch.setattr(session, "call", rejecting_call)
    adapter = started(config, ctx, session)
    await adapter.start(ctx)
    try:
        session.messages[21] = media_snapshot(21, file=None, downloadState="Available")
        for _ in range(3):
            with pytest.raises(RuntimeError):
                await adapter._scan_chat(10)
            clock[0] += config.poll_interval_seconds
            assert not ctx.admit_inbound.called
            assert adapter._cursors[10] < 21
        await adapter._scan_chat(10)
        call = ctx.admit_inbound.call_args
        descriptor = descriptor_of(call.args[0])
        assert descriptor.unavailable_reason == "content_missing"
        assert descriptor.kind == "image"
        assert call.kwargs["attachment"] is None
        assert adapter._cursors[10] == 21
        requests = [c for c in session.calls if c[0] == "download_full_message"]
        assert requests == [("download_full_message", (1, 21))] * 3
    finally:
        await adapter.stop()


async def test_a_failure_observation_and_a_rejection_count_one_attempt(
    config, context, media_blob, monkeypatch
):
    """One native interaction consumes at most one budget slot.

    A Failure snapshot is the completed report of the attempt the previous
    scan requested. When native also refuses the new request, that refusal
    must not charge the same interaction a second time: the budget still
    covers exactly three paced interactions before terminal admission.
    """
    import medre.adapters.chatmail.adapter as boundary

    clock = [100.0]
    monkeypatch.setattr(boundary, "monotonic", lambda: clock[0])
    ctx, _ = context
    ctx.attachments = make_seam()
    session = NativeSession(config)
    real_call = session.call

    async def rejecting_call(name, *args):
        if name == "download_full_message":
            session.calls.append((name, args))
            raise RpcCallError("Chatmail download was rejected by native")
        return await real_call(name, *args)

    monkeypatch.setattr(session, "call", rejecting_call)
    adapter = started(config, ctx, session)
    await adapter.start(ctx)
    try:
        session.messages[21] = media_snapshot(21, file=None, downloadState="Failure")
        for expected in (1, 2, 3):
            with pytest.raises(RuntimeError):
                await adapter._scan_chat(10)
            assert adapter._download_failures[(10, 21)] == expected
            clock[0] += config.poll_interval_seconds
        requests = [c for c in session.calls if c[0] == "download_full_message"]
        assert requests == [("download_full_message", (1, 21))] * 3
        await adapter._scan_chat(10)
        call = ctx.admit_inbound.call_args
        descriptor = descriptor_of(call.args[0])
        assert descriptor.unavailable_reason == "content_missing"
        assert descriptor.kind == "image"
        assert call.kwargs["attachment"] is None
        assert adapter._cursors[10] == 21
        assert (10, 21) not in adapter._download_failures
        assert (10, 21) not in adapter._download_requests
    finally:
        await adapter.stop()


async def test_failed_terminal_admission_keeps_the_exhausted_budget(
    config, context, media_blob, monkeypatch
):
    """A persistence retry repeats admission without restarting downloads."""
    import medre.adapters.chatmail.adapter as boundary

    clock = [100.0]
    monkeypatch.setattr(boundary, "monotonic", lambda: clock[0])
    ctx, _ = context
    ctx.attachments = make_seam()
    session = NativeSession(config)
    adapter = started(config, ctx, session)
    await adapter.start(ctx)
    try:
        session.messages[21] = media_snapshot(21, file=None, downloadState="Failure")
        for _ in range(3):
            await adapter._scan_chat(10)
            clock[0] += config.poll_interval_seconds
        ctx.admit_inbound.side_effect = RuntimeError("journal unavailable")
        with pytest.raises(RuntimeError):
            await adapter._scan_chat(10)
        assert adapter._download_failures[(10, 21)] >= DOWNLOAD_ATTEMPT_BUDGET
        ctx.admit_inbound.side_effect = None
        clock[0] += config.poll_interval_seconds
        await adapter._scan_chat(10)
        requests = [c for c in session.calls if c[0] == "download_full_message"]
        assert requests == [("download_full_message", (1, 21))] * 3
        assert adapter._cursors[10] == 21
        assert (10, 21) not in adapter._download_failures
    finally:
        await adapter.stop()


async def test_failed_download_budget_admits_content_missing_and_advances(
    config, context, media_blob, monkeypatch
):
    """Three paced native retries, then the media admits descriptor-only."""
    import medre.adapters.chatmail.adapter as boundary

    clock = [100.0]
    monkeypatch.setattr(boundary, "monotonic", lambda: clock[0])
    ctx, _ = context
    ctx.attachments = make_seam()
    session = NativeSession(config)
    adapter = started(config, ctx, session)
    await adapter.start(ctx)
    try:
        session.messages[21] = media_snapshot(21, file=None, downloadState="Failure")
        for _ in range(3):
            await adapter._scan_chat(10)
            clock[0] += config.poll_interval_seconds
            assert not ctx.admit_inbound.called
            assert adapter._cursors[10] < 21
        await adapter._scan_chat(10)
        call = ctx.admit_inbound.call_args
        descriptor = descriptor_of(call.args[0])
        assert descriptor.unavailable_reason == "content_missing"
        assert descriptor.kind == "image"
        assert descriptor.size_bytes == 3
        assert call.kwargs["attachment"] is None
        assert adapter._cursors[10] == 21
        requests = [c for c in session.calls if c[0] == "download_full_message"]
        assert requests == [("download_full_message", (1, 21))] * 3
    finally:
        await adapter.stop()


async def test_exhausted_placeholder_download_admits_content_missing(
    config, context, monkeypatch
):
    """A pinned Text pre-message placeholder admits the announced file facts.

    Core 2.72.0 stores attachment pre-messages with ``Viewtype::Text`` and
    ``DownloadState::Available`` (receive_imf.rs), while the RPC snapshot
    keeps the announced name and size (message.rs). Terminal admission
    must resolve it descriptor-only instead of advancing as text.
    """
    import medre.adapters.chatmail.adapter as boundary

    clock = [100.0]
    monkeypatch.setattr(boundary, "monotonic", lambda: clock[0])
    ctx, _ = context
    ctx.attachments = make_seam()
    session = NativeSession(config)
    adapter = started(config, ctx, session)
    await adapter.start(ctx)
    try:
        session.messages[21] = snapshot(
            21,
            downloadState="Failure",
            fileName="report.bin",
            fileBytes=1_000_000,
            text="",
        )
        for _ in range(4):
            await adapter._scan_chat(10)
            clock[0] += config.poll_interval_seconds
        call = ctx.admit_inbound.call_args
        event = call.args[0]
        assert event.event_kind == "message.file"
        descriptor = descriptor_of(event)
        assert descriptor.kind == "file"
        assert descriptor.unavailable_reason == "content_missing"
        assert descriptor.filename == "report.bin"
        assert descriptor.size_bytes == 1_000_000
        assert call.kwargs["attachment"] is None
        assert adapter._cursors[10] == 21
    finally:
        await adapter.stop()


async def test_evidenceless_text_placeholder_advances_without_admission(
    config, context, monkeypatch
):
    """Without native file evidence, Text is never proof the item is text.

    A pre-message whose metadata header was unusable carries no file facts;
    the item still advances without a fabricated admission.
    """
    import medre.adapters.chatmail.adapter as boundary

    clock = [100.0]
    monkeypatch.setattr(boundary, "monotonic", lambda: clock[0])
    ctx, _ = context
    session = NativeSession(config)
    adapter = started(config, ctx, session)
    await adapter.start(ctx)
    try:
        session.messages[21] = snapshot(21, downloadState="Failure", text="")
        for _ in range(4):
            await adapter._scan_chat(10)
            clock[0] += config.poll_interval_seconds
        assert not ctx.admit_inbound.called
        assert adapter._cursors[10] == 21
    finally:
        await adapter.stop()


async def test_exhausted_text_download_advances_without_admission(
    config, context, monkeypatch
):
    """A text download past its budget advances like Undecipherable media."""
    import medre.adapters.chatmail.adapter as boundary

    clock = [100.0]
    monkeypatch.setattr(boundary, "monotonic", lambda: clock[0])
    ctx, _ = context
    session = NativeSession(config)
    adapter = started(config, ctx, session)
    await adapter.start(ctx)
    try:
        session.messages[21] = snapshot(21, downloadState="Failure")
        for _ in range(4):
            await adapter._scan_chat(10)
            clock[0] += config.poll_interval_seconds
        assert not ctx.admit_inbound.called
        assert adapter._cursors[10] == 21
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
    seam = make_seam(timeout=0.05)
    ctx.attachments = seam
    session = NativeSession(config)
    adapter = started(config, ctx, session)

    def slow_read(path, cap):
        time.sleep(1.0)
        return b""

    monkeypatch.setattr(adapter, "_read_attachment_bytes", slow_read)
    await adapter.start(ctx)
    try:
        session.messages[21] = media_snapshot(21, file=str(media_blob))
        start = time.monotonic()
        with pytest.raises(RuntimeError):
            await adapter._scan_chat(10)
        # The configured deadline surfaces well below the simulated
        # one-second read; shutdown is excluded from the measurement.
        assert time.monotonic() - start < 0.5
        assert adapter._cursors[10] < 21
        # The stalled read keeps its permit until the actual read stops:
        # a replacement transfer cannot start in its place.
        with pytest.raises(AttachmentTransferPermitTimeoutError):
            async with seam.permits.acquire():
                pass
        deadline = time.monotonic() + 5.0
        while True:
            try:
                async with seam.permits.acquire():
                    break
            except AttachmentTransferPermitTimeoutError:
                # A permit that never returns is a leak the loop must
                # report, not spin on forever.
                assert (
                    time.monotonic() < deadline
                ), "the reaper never released the transfer permit"
                await asyncio.sleep(0.05)
    finally:
        await adapter.stop()


async def test_shutdown_cancellation_keeps_the_read_permit(
    config, context, media_blob, monkeypatch
):
    """A cancelled wait hands the permit to the reaper like a deadline."""
    ctx, _ = context
    seam = make_seam(timeout=5.0)
    ctx.attachments = seam
    session = NativeSession(config)
    adapter = started(config, ctx, session)

    release = threading.Event()

    def slow_read(path, cap):
        release.wait(5.0)
        with open(path, "rb") as handle:
            return handle.read(cap + 1)

    monkeypatch.setattr(adapter, "_read_attachment_bytes", slow_read)
    await adapter.start(ctx)
    try:
        session.messages[21] = media_snapshot(21, file=str(media_blob))
        scan = asyncio.ensure_future(adapter._scan_chat(10))
        await asyncio.sleep(0.2)
        scan.cancel()
        with pytest.raises(asyncio.CancelledError):
            await scan
        # The shielded read keeps running, and its permit keeps counting.
        with pytest.raises(AttachmentTransferPermitTimeoutError):
            async with seam.permits.acquire():
                pass
        release.set()
        deadline = time.monotonic() + 5.0
        while True:
            try:
                async with seam.permits.acquire():
                    break
            except AttachmentTransferPermitTimeoutError:
                assert time.monotonic() < deadline, "permit leaked after cancel"
                await asyncio.sleep(0.05)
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
