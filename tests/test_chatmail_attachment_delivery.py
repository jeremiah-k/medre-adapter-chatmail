"""Outbound Chatmail attachments: rendering, seam delivery and native handoff."""

import asyncio
import os
import threading
import time
from datetime import datetime, timezone

import msgspec
import pytest
from attachment_seam import FILE_REF, PHOTO_BYTES, StubContent, make_seam
from conftest import ManualIngressAdapter, NativeSession, attempt, rendered
from medre.core.contracts.adapter import AdapterPermanentError, AdapterSendError
from medre.core.contracts.delivery import (
    DeferredHandoffCompleted,
    DeferredHandoffFailed,
)
from medre.core.events.attachments import (
    ATTACHMENT_PAYLOAD_KEY,
    attachment_descriptor_from_event_payload,
)
from medre.core.events.canonical import CanonicalEvent, EventMetadata
from medre.core.ingress import AttachmentTransferPermitTimeoutError
from medre.core.rendering.renderer import RenderingContext

from medre.adapters.chatmail.adapter import validate_payload
from medre.adapters.chatmail.renderer import (
    ChatmailAttachmentUnavailableError,
    ChatmailRenderer,
)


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


class StalledContent:
    """Retained content whose load blocks in a worker past any deadline."""

    def __init__(self, inner, started, release):
        self.inner = inner
        self.started = started
        self.release = release

    async def load_for_event(self, event_id, content_ref):
        await asyncio.to_thread(self._stall)
        return await self.inner.load_for_event(event_id, content_ref)

    def _stall(self):
        self.started.set()
        self.release.wait(5.0)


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
    with pytest.raises(
        ChatmailAttachmentUnavailableError,
        match="attachment_unavailable:content_missing",
    ):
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


async def test_render_file_event_without_descriptor_fails_closed(config):
    renderer = ChatmailRenderer({"mail": config})
    source = file_event()
    event = msgspec.structs.replace(
        source,
        payload={
            key: value
            for key, value in source.payload.items()
            if key != ATTACHMENT_PAYLOAD_KEY
        },
    )
    with pytest.raises(
        ChatmailAttachmentUnavailableError,
        match="attachment_unavailable:not_retained",
    ):
        await renderer.render(event, rendering_context())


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
        assert rows and adapter.journal.file_data(rows[0]["identity"]) == PHOTO_BYTES
        assert rows[0]["file_name"] == "photo.jpg"
        assert rows[0]["file_mime"] == "image/jpeg"
        assert rows[0]["status"] == "queued"
    finally:
        await adapter.stop()


async def test_deliver_releases_the_transfer_permit(config, context, monkeypatch):
    ctx, _ = context
    content = StubContent({("event", FILE_REF): PHOTO_BYTES})
    seam = make_seam(content=content)
    ctx.attachments = seam
    session = NativeSession(config)
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    provenance = attempt()
    try:
        await adapter.deliver(rendered_file_result(provenance))
        # The single permit must be free again for the next transfer.
        async with seam.permits.acquire():
            pass

        # Repeat delivery compares the already-journaled blob row: that
        # comparison materializes the stored bytes again, so it must run
        # under the transfer permit like any other blob read.
        enqueue_started = threading.Event()
        release_enqueue = threading.Event()
        original_enqueue = adapter.journal.enqueue

        def spied_enqueue(*args, **kwargs):
            original_enqueue(*args, **kwargs)
            enqueue_started.set()
            release_enqueue.wait(5.0)

        monkeypatch.setattr(adapter.journal, "enqueue", spied_enqueue)
        delivery = asyncio.ensure_future(
            adapter.deliver(rendered_file_result(provenance))
        )
        assert await asyncio.to_thread(enqueue_started.wait, 5.0)
        with pytest.raises(AttachmentTransferPermitTimeoutError):
            async with seam.permits.acquire():
                pass
        release_enqueue.set()
        await delivery
        # The gate released once the comparison returned.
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


async def test_stage_deadline_keeps_the_permit_until_the_load_stops(config, context):
    """A stalled retained load past the deadline still counts against the cap."""
    ctx, _ = context
    started = threading.Event()
    release = threading.Event()
    content = StalledContent(
        StubContent({("event", FILE_REF): PHOTO_BYTES}), started, release
    )
    seam = make_seam(timeout=0.05, content=content)
    ctx.attachments = seam
    session = NativeSession(config)
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    try:
        start = time.monotonic()
        with pytest.raises(AdapterSendError, match="deadline"):
            await adapter.deliver(rendered_file_result(attempt()))
        # The configured deadline surfaces well below the simulated
        # one-second load; the load itself is still draining in its worker.
        assert time.monotonic() - start < 1.0
        assert await asyncio.to_thread(started.wait, 5.0)
        # The permit stays held while the load runs: no replacement
        # transfer can start in its place.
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
                # A permit that never returns is a leak the loop must
                # report, not spin on forever.
                assert (
                    time.monotonic() < deadline
                ), "the reaper never released the transfer permit"
                await asyncio.sleep(0.05)
    finally:
        await adapter.stop()


async def test_stage_cancellation_keeps_the_load_permit(config, context):
    """A cancelled staging wait hands the permit to the reaper like a deadline."""
    ctx, _ = context
    started = threading.Event()
    release = threading.Event()
    content = StalledContent(
        StubContent({("event", FILE_REF): PHOTO_BYTES}), started, release
    )
    seam = make_seam(timeout=5.0, content=content)
    ctx.attachments = seam
    session = NativeSession(config)
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    try:
        delivery = asyncio.ensure_future(
            adapter.deliver(rendered_file_result(attempt()))
        )
        assert await asyncio.to_thread(started.wait, 5.0)
        delivery.cancel()
        with pytest.raises(asyncio.CancelledError):
            await delivery
        # The shielded load keeps running, and its permit keeps counting.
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


class StalledJournal:
    """Durable write whose enqueue comparison blocks in a worker."""

    def __init__(self, inner, started, release):
        self.inner = inner
        self.started = started
        self.release = release

    def enqueue(self, *args):
        self.started.set()
        self.release.wait(5.0)
        return self.inner.enqueue(*args)

    def __getattr__(self, name):
        return getattr(self.inner, name)


async def test_enqueue_cancellation_keeps_the_compare_permit(config, context):
    """A cancelled enqueue hands the held permit to the reaper like staging."""
    ctx, _ = context
    seam = make_seam(content=StubContent({("event", FILE_REF): PHOTO_BYTES}))
    ctx.attachments = seam
    session = NativeSession(config)
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    try:
        started = threading.Event()
        release = threading.Event()
        adapter.journal = StalledJournal(adapter.journal, started, release)
        delivery = asyncio.ensure_future(
            adapter.deliver(rendered_file_result(attempt()))
        )
        assert await asyncio.to_thread(started.wait, 5.0)
        delivery.cancel()
        with pytest.raises(asyncio.CancelledError):
            await delivery
        # The worker keeps comparing stored bytes, and its permit keeps
        # counting: no replacement transfer can start in its place.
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


async def test_flush_cancel_still_discards_the_eventual_staging_file(
    config, context, monkeypatch
):
    """A shutdown cancellation must not orphan the staging worker's file."""
    import medre.adapters.chatmail.adapter as boundary

    ctx, _ = context
    content = StubContent({("event", FILE_REF): PHOTO_BYTES})
    ctx.attachments = make_seam(content=content)
    session = NativeSession(config)
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    try:
        await adapter.deliver(rendered_file_result(attempt()))

        staging_started = threading.Event()
        release_stage = threading.Event()
        original_stage = boundary._stage_file

        def slow_stage(state_dir, data):
            path = original_stage(state_dir, data)
            staging_started.set()
            release_stage.wait(5.0)
            return path

        monkeypatch.setattr(boundary, "_stage_file", slow_stage)
        flush = asyncio.ensure_future(adapter._flush())
        assert await asyncio.to_thread(staging_started.wait, 5.0)
        flush.cancel()
        # The cancelled staging await does not stop the worker: the flush
        # task must wait for the file it wrote and remove it before dying.
        release_stage.set()
        with pytest.raises(asyncio.CancelledError):
            await flush
        assert not any(
            entry.name.startswith("chatmail-send-")
            for entry in os.scandir(config.state_dir)
        )
        assert adapter.journal.rows()[0]["status"] == "queued"
    finally:
        await adapter.stop()


async def test_flush_cancel_keeps_a_completed_send_pending(
    config, context, monkeypatch
):
    """A cancellation after send_msg returns must not bury a completed send."""
    import medre.adapters.chatmail.adapter as boundary

    ctx, _ = context
    content = StubContent({("event", FILE_REF): PHOTO_BYTES})
    ctx.attachments = make_seam(content=content)
    session = NativeSession(config)
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    try:
        await adapter.deliver(rendered_file_result(attempt()))

        discard_started = threading.Event()
        release_discard = threading.Event()
        original_discard = boundary._discard_file

        def slow_discard(path):
            discard_started.set()
            release_discard.wait(5.0)
            original_discard(path)

        monkeypatch.setattr(boundary, "_discard_file", slow_discard)
        flush = asyncio.ensure_future(adapter._flush())
        assert await asyncio.to_thread(discard_started.wait, 5.0)
        flush.cancel()
        # The discard worker still removes the file once released; the
        # completed send must already be persisted before that cleanup.
        release_discard.set()
        with pytest.raises(asyncio.CancelledError):
            await flush
        row = adapter.journal.rows()[0]
        assert row["status"] == "pending"
        assert row["native"] in session.messages
        # Reopening the queue must not mark the completed send uncertain.
        ctx.report_delivery_feedback.reset_mock()
        await adapter._flush()
        assert not ctx.report_delivery_feedback.called
    finally:
        await adapter.stop()


async def test_flush_reads_journaled_bytes_under_the_transfer_permit(config, context):
    """The full-blob journal read re-enters the runtime concurrency gate."""
    ctx, _ = context
    content = StubContent({("event", FILE_REF): PHOTO_BYTES})
    seam = make_seam(content=content)
    ctx.attachments = seam
    session = NativeSession(config)
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    try:
        await adapter.deliver(rendered_file_result(attempt()))
        # The single permit is occupied: the journaled read waits like any
        # other binary transfer instead of bypassing the gate.
        async with seam.permits.acquire():
            with pytest.raises(AdapterSendError) as excinfo:
                await adapter._flush()
            assert excinfo.value.transient
        assert adapter.journal.rows()[0]["status"] == "queued"
        assert not any(
            entry.name.startswith("chatmail-send-")
            for entry in os.scandir(config.state_dir)
        )
        # Once the gate frees, the same flush submits the attempt.
        await adapter._flush()
        assert adapter.journal.rows()[0]["status"] == "pending"
    finally:
        await adapter.stop()


async def test_flush_bounds_a_stalled_staging_cleanup(config, context, monkeypatch):
    """A stalled staging write cannot hold the cancelled flush forever."""
    import medre.adapters.chatmail.adapter as boundary

    ctx, _ = context
    content = StubContent({("event", FILE_REF): PHOTO_BYTES})
    ctx.attachments = make_seam(content=content)
    session = NativeSession(config)
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    try:
        await adapter.deliver(rendered_file_result(attempt()))

        staging_started = threading.Event()
        release_stage = threading.Event()
        original_stage = boundary._stage_file

        def stalled_stage(state_dir, data):
            path = original_stage(state_dir, data)
            staging_started.set()
            release_stage.wait(10.0)
            return path

        monkeypatch.setattr(boundary, "_stage_file", stalled_stage)
        monkeypatch.setattr(boundary, "STAGING_CLEANUP_WAIT_SECONDS", 0.05)
        flush = asyncio.ensure_future(adapter._flush())
        assert await asyncio.to_thread(staging_started.wait, 5.0)
        flush.cancel()
        start = time.monotonic()
        with pytest.raises(asyncio.CancelledError):
            await flush
        # The bounded cleanup gave up on the stalled worker promptly; the
        # late completion still removes the file it wrote.
        assert time.monotonic() - start < 5.0
        staged = [
            entry.path
            for entry in os.scandir(config.state_dir)
            if entry.name.startswith("chatmail-send-")
        ]
        assert staged
        release_stage.set()
        deadline = time.monotonic() + 5.0
        while staged:
            # os.path.exists is blocking in async code; poll the listing.
            staged = [
                entry.path
                for entry in os.scandir(config.state_dir)
                if entry.name.startswith("chatmail-send-")
            ]
            if not staged:
                break
            assert time.monotonic() < deadline, "late cleanup never discarded"
            await asyncio.sleep(0.05)
    finally:
        await adapter.stop()


async def test_flush_refuses_journaled_bytes_over_the_current_budget(config, context):
    """A budget tightened after admission never sends over-cap bytes."""
    ctx, _ = context
    content = StubContent({("event", FILE_REF): PHOTO_BYTES})
    ctx.attachments = make_seam(content=content)
    session = NativeSession(config)
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    try:
        await adapter.deliver(rendered_file_result(attempt()))
        # Exercise the flush-time limit independently of admission.
        ctx.attachments = make_seam(max_attachment_bytes=8)
        await adapter._flush()
        assert not session.sent
        assert not any(
            entry.name.startswith("chatmail-send-")
            for entry in os.scandir(config.state_dir)
        )
        feedback = ctx.report_delivery_feedback.call_args.args[0]
        assert isinstance(feedback, DeferredHandoffFailed)
        assert feedback.outcome == "permanent_failed"
        assert "budget" in feedback.error
        assert not adapter.journal.rows()
    finally:
        await adapter.stop()


async def test_flush_refuses_a_missing_journaled_blob(config, context, monkeypatch):
    """A lost staged blob must not degrade the message to a bare caption."""
    ctx, _ = context
    content = StubContent({("event", FILE_REF): PHOTO_BYTES})
    ctx.attachments = make_seam(content=content)
    session = NativeSession(config)
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    try:
        await adapter.deliver(rendered_file_result(attempt()))
        monkeypatch.setattr(adapter.journal, "file_data", lambda identity: None)
        await adapter._flush()
        assert not session.sent
        assert not any(
            entry.name.startswith("chatmail-send-")
            for entry in os.scandir(config.state_dir)
        )
        feedback = ctx.report_delivery_feedback.call_args.args[0]
        assert isinstance(feedback, DeferredHandoffFailed)
        assert feedback.outcome == "permanent_failed"
        assert not adapter.journal.rows()
    finally:
        await adapter.stop()


async def test_flush_text_rows_never_read_a_blob(config, context, monkeypatch):
    """Text-only attempts submit without touching staged attachment bytes."""
    ctx, _ = context
    ctx.attachments = make_seam()
    session = NativeSession(config)
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    try:
        await adapter.deliver(rendered(attempt()))
        reads: list[str] = []
        original = adapter.journal.file_data

        def spy(identity):
            reads.append(identity)
            return original(identity)

        monkeypatch.setattr(adapter.journal, "file_data", spy)
        await adapter._flush()
        assert reads == []
        assert session.sent and session.sent[0][2]["text"] == "Rendered message"
        assert adapter.journal.rows()[0]["status"] == "pending"
    finally:
        await adapter.stop()


async def test_flush_derives_a_filename_from_the_mime_type(config, context):
    """A descriptor without a filename keeps a stable, typed native name."""
    ctx, _ = context
    content = StubContent({("event", FILE_REF): PHOTO_BYTES})
    ctx.attachments = make_seam(content=content)
    session = NativeSession(config)
    adapter = ManualIngressAdapter(config, session_factory=lambda _: session)
    await adapter.start(ctx)
    try:
        result = rendered(
            attempt(),
            payload={
                "text": "A photo",
                "chat_id": 10,
                ATTACHMENT_PAYLOAD_KEY: {
                    "kind": "file",
                    "mime_type": "application/pdf",
                    "size_bytes": len(PHOTO_BYTES),
                    "content_ref": FILE_REF,
                },
            },
        )
        await adapter.deliver(result)
        rows = adapter.journal.rows()
        assert rows[0]["file_name"] is None
        await adapter._flush()
        draft = session.sent[0][2]
        assert draft["filename"] == "chatmail-attachment.pdf"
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
