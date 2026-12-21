"""Opt-in native adapter proof using two dedicated, preconfigured profiles."""

import asyncio
import json
import logging
import os
import tomllib
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import msgspec
import pytest
from attachment_seam import RetainedContent, make_seam
from conftest import wait_until
from medre.core.contracts.adapter import AdapterContext
from medre.core.contracts.delivery import DeferredHandoffCompleted
from medre.core.events.attachments import (
    ATTACHMENT_PAYLOAD_KEY,
    attachment_descriptor_from_event_payload,
    declared_descriptor_from_event_payload,
)
from medre.core.events.canonical import EventRelation, RelationTargetFact
from medre.core.events.delivery import DeliveryAttemptProvenance
from medre.core.ingress import AttachmentLimits
from medre.core.rendering.renderer import RenderingContext

from medre.adapters.chatmail.adapter import ChatmailAdapter
from medre.adapters.chatmail.config import ChatmailConfig
from medre.adapters.chatmail.renderer import ChatmailRenderer
from medre.adapters.chatmail.session import ChatmailSession
from medre.adapters.chatmail.stopped_declaration import declaration

pytestmark = [pytest.mark.live, pytest.mark.timeout(90)]
#: Real-profile media transfers ride the same runtime seam budgets offline
#: reads use; the deadline bounds one blob read or load, never the native
#: download itself.
ATTACHMENT_TRANSFER_TIMEOUT_SECONDS = 30.0

#: A real one-pixel PNG. Native derives the image view type and MIME from
#: the transfer, so the media case carries valid image bytes rather than a
#: text-shaped placeholder.
MEDIA_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
)


async def test_native_group_ingress_and_deferred_smtp_handoff(tmp_path):
    """Two-profile native proof: ingress, restart recovery, renderer-derived reply.

    Requires a private two-profile fixture. The delivered reply is rendered by
    ChatmailRenderer from a bound reply relation so the peer snapshot verifies
    renderer-derived quote selection, attribution prefix and sender override,
    not hand-built payload literals.
    """
    path = os.environ.get("MEDRE_CHATMAIL_TEST_CONFIG")
    if not path:
        pytest.skip("Set MEDRE_CHATMAIL_TEST_CONFIG to a private two-profile fixture")
    settings = json.loads(await asyncio.to_thread(Path(path).read_text))
    bot_chat, peer_chat = settings["bot_chat_id"], settings["peer_chat_id"]
    bot_config = ChatmailConfig(
        "mail",
        accounts_dir=settings["bot_accounts_dir"],
        account_id=settings["bot_account_id"],
        chats=(bot_chat,),
        state_dir=str(tmp_path),
        # Same-transport defaults show only the sender in the body. Exercise
        # both attribution fields independently of that default.
        relay_prefix="[{origin_label}] {sender}: ",
        poll_interval_seconds=0.2,
    )
    peer_config = ChatmailConfig(
        "peer",
        accounts_dir=settings["peer_accounts_dir"],
        account_id=settings["peer_account_id"],
    )
    peer = ChatmailSession(peer_config)
    bot = ChatmailAdapter(bot_config)
    inbound, feedback = asyncio.Queue(), asyncio.Queue()
    admissions = []
    checkpoints = {}

    async def publish(event):
        await inbound.put(event)

    async def admit(event, provenance, *, attachment=None):
        assert provenance in {"live", "recovered"}
        admissions.append((event.payload["body"], provenance))
        await inbound.put(event)

    async def load(stream):
        return checkpoints.get(stream)

    async def commit(stream, cursor, metadata):
        from types import SimpleNamespace

        checkpoints[stream] = SimpleNamespace(cursor=cursor, metadata_json=metadata)

    nonce = f"MEDRE Chatmail {uuid4().hex}"
    attachments = make_seam(
        content=RetainedContent(),
        max_attachment_bytes=AttachmentLimits().max_attachment_bytes,
        timeout=ATTACHMENT_TRANSFER_TIMEOUT_SECONDS,
        max_concurrent=2,
        acquire_timeout=5.0,
    )
    try:
        await peer.start()
        for account, conversation in ((peer_config.account_id, peer_chat),):
            info = await peer.call("get_basic_chat_info", account, conversation)
            assert (
                info["chatType"] == "Group"
            ), "The live fixture must select a group conversation"
        await peer.call("start_io", peer_config.account_id)
        await bot.start(
            AdapterContext(
                "mail",
                publish,
                logging.getLogger("chatmail-live"),
                lambda: datetime.now(timezone.utc),
                asyncio.Event(),
                admit_inbound=admit,
                load_checkpoint=load,
                commit_checkpoint=commit,
                report_delivery_feedback=feedback.put,
                attachments=attachments,
            )
        )
        original_id = await peer.call(
            "send_msg", peer_config.account_id, peer_chat, {"text": nonce}
        )
        async with asyncio.timeout(30):
            while (event := await inbound.get()).payload["body"] != nonce:
                pass
        assert event.source_channel_id == str(bot_chat)
        quoted = nonce + " quoted"
        await peer.call(
            "send_msg",
            peer_config.account_id,
            peer_chat,
            {"text": quoted, "quotedMessageId": original_id},
        )
        async with asyncio.timeout(30):
            while (quote_event := await inbound.get()).payload["body"] != quoted:
                pass
        assert quote_event.relations[0].target_native_ref == event.source_native_ref
        # Kill the real RPC server, rather than a session double, then prove
        # that a fresh profile owner resumes the same group stream.
        process = bot.session.rpc.process
        process.kill()
        await asyncio.to_thread(process.wait, 2)
        await wait_until(lambda: bot._reconnects > 0, timeout=20)
        assert bot.session.rpc.process.pid != process.pid
        assert not bot._task.done()

        # Receive into native storage while MEDRE is stopped. Its new adapter
        # instance must recover this message beyond the saved core checkpoint.
        await bot.stop()
        receiver = ChatmailSession(bot_config)
        offline = nonce + " offline"
        try:
            await receiver.start()
            await receiver.call("start_io", bot_config.account_id)
            await peer.call(
                "send_msg", peer_config.account_id, peer_chat, {"text": offline}
            )
            async with asyncio.timeout(30):
                while True:
                    ids = await receiver.call(
                        "get_message_ids", bot_config.account_id, bot_chat, False, False
                    )
                    snapshots = [
                        await receiver.call("get_message", bot_config.account_id, mid)
                        for mid in ids
                    ]
                    if any(row["text"] == offline for row in snapshots):
                        break
                    receiver.wake.clear()
                    try:
                        await asyncio.wait_for(receiver.wake.wait(), 0.2)
                    except TimeoutError:
                        pass
        finally:
            await receiver.stop()
        ctx = bot.ctx
        bot = ChatmailAdapter(bot_config)
        await bot.start(ctx)
        async with asyncio.timeout(10):
            while (recovered := await inbound.get()).payload["body"] != offline:
                pass
        assert (offline, "recovered") in admissions
        assert recovered.source_channel_id == str(bot_chat)
        provenance = DeliveryAttemptProvenance(
            event_id=nonce,
            delivery_plan_id=nonce,
            target_adapter="mail",
            target_channel=str(bot_chat),
            outbox_id=nonce,
            attempt_number=1,
            source="live",
        )
        # Deliver a renderer-derived reply so the release gate exercises the
        # same native reference selection, attribution and fallback derivation
        # the live pipeline uses, not a hand-built payload.
        reply_event = msgspec.structs.replace(
            event,
            event_id=nonce,
            payload={"text": nonce + " reply"},
            relations=(
                EventRelation(
                    relation_type="reply",
                    target_event_id=event.event_id,
                    target_native_ref=None,
                    key=None,
                    fallback_text=str(event.payload["body"]),
                    target_fact=RelationTargetFact(
                        status="bound",
                        adapter="mail",
                        native_channel_id=str(bot_chat),
                        # The accepted inbound native ref survives core
                        # checkpoint and native profile restart; it must not
                        # be rebound to a different chat or local profile on
                        # outbound submission.
                        native_message_id=event.source_native_ref.native_message_id,
                    ),
                ),
            ),
        )
        reply_result = await ChatmailRenderer({"mail": bot_config}).render(
            reply_event,
            RenderingContext(
                target_adapter="mail",
                target_channel=str(bot_chat),
                target_platform="chatmail",
                delivery_strategy="direct",
                source_origin_label="Reply qualification",
            ),
        )
        sender = event.metadata.native.data["chatmail"]["sender_label"]
        assert reply_result.payload["text"] == (
            f"[Reply qualification] {sender}: {nonce} reply"
        )
        assert reply_result.payload["override_sender_name"] == (
            f"{sender} [Reply qualification]"
        )
        assert reply_result.payload["reply_native_ref"] == (
            event.source_native_ref.native_message_id
        )
        handoff = await bot.deliver(
            replace(reply_result, attempt_provenance=provenance)
        )
        assert handoff.disposition == "deferred"
        async with asyncio.timeout(30):
            fact = await feedback.get()
        assert isinstance(fact, DeferredHandoffCompleted)
        assert fact.handoff.confirmation_level == "remote_service"
        async with asyncio.timeout(30):
            found = False
            while not found:
                peer.wake.clear()
                for message_id in await peer.call(
                    "get_message_ids", peer_config.account_id, peer_chat, False, False
                ):
                    snapshot = await peer.call(
                        "get_message", peer_config.account_id, message_id
                    )
                    if (
                        snapshot["fromId"] != 1
                        and snapshot["text"] == reply_result.payload["text"]
                    ):
                        assert snapshot.get("overrideSenderName") == (
                            reply_result.payload.get("override_sender_name")
                        )
                        quote = snapshot.get("quote", {})
                        assert quote.get("kind") == "WithMessage"
                        assert quote.get("messageId") == original_id
                        assert quote.get("chatId") == peer_chat
                        found = True
                        break
                if not found:
                    try:
                        await asyncio.wait_for(peer.wake.wait(), 1)
                    except TimeoutError:
                        pass
    finally:
        try:
            await bot.stop()
        finally:
            await peer.stop()


@pytest.mark.timeout(240)
async def test_live_media_roundtrip_pins_blob_refusal_contract(tmp_path):
    """Media both directions on real profiles, then the stopped-state refusal.

    The peer's image admits through the runtime attachment seam with verified
    bytes, the profile's native blob store gains exactly those bytes, the
    renderer derives a native media reply from the retained content, and the
    peer's own download returns byte-identical content. A blob-bearing profile
    then refuses stopped-state capture selection exactly as documented.
    """
    path = os.environ.get("MEDRE_CHATMAIL_TEST_CONFIG")
    if not path:
        pytest.skip("Set MEDRE_CHATMAIL_TEST_CONFIG to a private two-profile fixture")
    settings = json.loads(await asyncio.to_thread(Path(path).read_text))
    bot_chat, peer_chat = settings["bot_chat_id"], settings["peer_chat_id"]
    bot_config = ChatmailConfig(
        "mail",
        accounts_dir=settings["bot_accounts_dir"],
        account_id=settings["bot_account_id"],
        chats=(bot_chat,),
        state_dir=str(tmp_path),
        relay_prefix="[{origin_label}] {sender}: ",
        poll_interval_seconds=0.2,
    )
    # Capture selection weighs the account registry before blob state, so
    # the closing refusal is attributable to this case's media only when the
    # fixture's bot profile carries exactly the configured account.
    registry = tomllib.loads(
        await asyncio.to_thread(
            (Path(settings["bot_accounts_dir"]) / "accounts.toml").read_text
        )
    )
    assert (
        registry.get("accounts_order") == [bot_config.account_id]
        and len(registry.get("accounts", [])) == 1
    ), (
        "the live media fixture requires a single-account bot profile: "
        "a multi-account registry refuses capture selection for account "
        "reasons before blob state"
    )
    peer_config = ChatmailConfig(
        "peer",
        accounts_dir=settings["peer_accounts_dir"],
        account_id=settings["peer_account_id"],
    )
    peer = ChatmailSession(peer_config)
    bot = ChatmailAdapter(bot_config)
    inbound, feedback = asyncio.Queue(), asyncio.Queue()
    admitted = []
    checkpoints = {}

    async def publish(event):
        await inbound.put(event)

    async def admit(event, provenance, *, attachment=None):
        assert provenance in {"live", "recovered"}
        admitted.append((event, provenance, attachment))
        await inbound.put(event)

    async def load(stream):
        return checkpoints.get(stream)

    async def commit(stream, cursor, metadata):
        from types import SimpleNamespace

        checkpoints[stream] = SimpleNamespace(cursor=cursor, metadata_json=metadata)

    caption = f"MEDRE media {uuid4().hex}"
    media_path = tmp_path / "photo.png"
    await asyncio.to_thread(media_path.write_bytes, MEDIA_BYTES)
    attachments = make_seam(
        content=RetainedContent(),
        max_attachment_bytes=AttachmentLimits().max_attachment_bytes,
        timeout=ATTACHMENT_TRANSFER_TIMEOUT_SECONDS,
        max_concurrent=2,
        acquire_timeout=5.0,
    )
    try:
        await peer.start()
        await peer.call("start_io", peer_config.account_id)
        await bot.start(
            AdapterContext(
                "mail",
                publish,
                logging.getLogger("chatmail-live-media"),
                lambda: datetime.now(timezone.utc),
                asyncio.Event(),
                admit_inbound=admit,
                load_checkpoint=load,
                commit_checkpoint=commit,
                report_delivery_feedback=feedback.put,
                attachments=attachments,
            )
        )
        await peer.call(
            "send_msg",
            peer_config.account_id,
            peer_chat,
            {"text": caption, "file": str(media_path)},
        )
        async with asyncio.timeout(45):
            while True:
                event = await inbound.get()
                if (
                    event.event_kind == "message.file"
                    and event.payload["body"] == caption
                ):
                    break
        media = next(
            (
                attachment
                for admitted_event, _, attachment in admitted
                if admitted_event is event
            ),
            None,
        )
        assert media is not None and media.data == MEDIA_BYTES
        declared = declared_descriptor_from_event_payload(event.payload)
        assert declared is not None and declared.kind == "image"
        # Native blob admission: the profile's own blob store carries the
        # exact bytes the seam read. This population is what arms the
        # stopped-state refusal asserted at the end of the case.
        blob_dir = Path(await bot.session.call("get_blob_dir", bot_config.account_id))
        assert blob_dir.name == "dc.db-blobs"

        def blob_store_carries_the_bytes():
            try:
                return any(
                    entry.is_file() and entry.read_bytes() == MEDIA_BYTES
                    for entry in blob_dir.iterdir()
                )
            except OSError:
                return False

        await wait_until(blob_store_carries_the_bytes, timeout=10)
        # The renderer derives the native media reply from retained content;
        # the descriptor payload mirrors what core retention writes between
        # admission and rendering.
        reply_id = f"MEDRE media reply {uuid4().hex}"
        content_ref = attachments.content.retain(reply_id, media.data)
        reply_payload = dict(event.payload)
        reply_payload[ATTACHMENT_PAYLOAD_KEY] = {
            "kind": declared.kind,
            "filename": declared.filename,
            "mime_type": declared.mime_type,
            "size_bytes": len(media.data),
            "content_ref": content_ref,
        }
        reply_event = msgspec.structs.replace(
            event,
            event_id=reply_id,
            payload=reply_payload,
            relations=(
                EventRelation(
                    relation_type="reply",
                    target_event_id=event.event_id,
                    target_native_ref=None,
                    key=None,
                    fallback_text=str(event.payload["body"]),
                    target_fact=RelationTargetFact(
                        status="bound",
                        adapter="mail",
                        native_channel_id=str(bot_chat),
                        native_message_id=event.source_native_ref.native_message_id,
                    ),
                ),
            ),
        )
        reply_result = await ChatmailRenderer({"mail": bot_config}).render(
            reply_event,
            RenderingContext(
                target_adapter="mail",
                target_channel=str(bot_chat),
                target_platform="chatmail",
                delivery_strategy="direct",
                source_origin_label="Media qualification",
            ),
        )
        sender = event.metadata.native.data["chatmail"]["sender_label"]
        assert reply_result.payload["text"] == (
            f"[Media qualification] {sender}: {caption}"
        )
        assert reply_result.payload["reply_native_ref"] == (
            event.source_native_ref.native_message_id
        )
        outbound = attachment_descriptor_from_event_payload(reply_result.payload)
        assert (
            outbound is not None
            and outbound.retained
            and outbound.content_ref == content_ref
        )
        provenance = DeliveryAttemptProvenance(
            event_id=reply_id,
            delivery_plan_id=reply_id,
            target_adapter="mail",
            target_channel=str(bot_chat),
            outbox_id=reply_id,
            attempt_number=1,
            source="live",
        )
        handoff = await bot.deliver(
            replace(reply_result, attempt_provenance=provenance)
        )
        assert handoff.disposition == "deferred"
        async with asyncio.timeout(45):
            fact = await feedback.get()
        assert isinstance(fact, DeferredHandoffCompleted)
        assert fact.handoff.confirmation_level == "remote_service"
        rendered_text = reply_result.payload["text"]
        # Peer byte identity: its own native download returns the exact
        # retained bytes. Queue and relay acceptance never substitute for it.
        async with asyncio.timeout(45):
            found = False
            while not found:
                peer.wake.clear()
                for message_id in await peer.call(
                    "get_message_ids", peer_config.account_id, peer_chat, False, False
                ):
                    snapshot = await peer.call(
                        "get_message", peer_config.account_id, message_id
                    )
                    if not (
                        snapshot.get("fromId") != 1
                        and snapshot.get("text") == rendered_text
                    ):
                        continue
                    state = snapshot.get("downloadState")
                    if state != "Done":
                        # Native owns InProgress transfers; a request fires
                        # only before pickup or after a failed attempt.
                        if state in {"Available", "Failure"}:
                            await peer.call(
                                "download_full_message",
                                peer_config.account_id,
                                message_id,
                            )
                        continue
                    peer_file = snapshot.get("file")
                    if peer_file:
                        assert (
                            await asyncio.to_thread(Path(peer_file).read_bytes)
                            == MEDIA_BYTES
                        )
                        found = True
                        break
                if not found:
                    try:
                        await asyncio.wait_for(peer.wake.wait(), 1)
                    except TimeoutError:
                        pass
        # Media traffic leaves the profile blob-bearing; capture selection
        # must refuse it exactly as the stopped-state contract documents.
        await bot.stop()
        exclusion = declaration().local_exclusion(bot_config, adapter_id="mail")
        try:
            coverage = declaration().resolve_coverage(bot_config, adapter_id="mail")
        finally:
            exclusion.close()
        assert coverage.state_class == "unsupported"
        assert "nonempty blob state requires coherent native export" in coverage.notes
    finally:
        try:
            await bot.stop()
        finally:
            await peer.stop()
