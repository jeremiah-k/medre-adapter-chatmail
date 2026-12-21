"""Durable ingress and deferred SMTP handoff through a dedicated profile."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from time import monotonic
from typing import Any

from medre.core.contracts.adapter import (
    AdapterCapabilities,
    AdapterContext,
    AdapterContract,
    AdapterHandoffResult,
    AdapterInfo,
    AdapterPermanentError,
    AdapterRole,
    AdapterSendError,
)
from medre.core.contracts.delivery import (
    DeferredHandoffCompleted,
    DeferredHandoffFailed,
)
from medre.core.events.attachments import (
    ATTACHMENT_PAYLOAD_KEY,
    AttachmentDescriptor,
    AttachmentDescriptorError,
    declared_descriptor_from_event_payload,
)
from medre.core.ingress import (
    AttachmentContentUnavailableError,
    AttachmentTransferPermitTimeoutError,
    InboundAttachmentContent,
    IngressProvenance,
)
from medre.core.rendering.renderer import RenderingResult
from medre.core.supervision.diagnostic_contract import COMMON_DIAGNOSTIC_KEYS

from .codec import (
    MEDIA_VIEW_TYPES,
    ChatmailCodec,
    attachment_unavailable,
    chat_facts,
    native_id,
)
from .config import ChatmailConfig, plain_text, sender_name
from .session import ChatmailSession, RpcCallError, SessionError
from .startup_info import build_startup_info
from .state import Journal, PendingLimitError

CAPABILITIES = AdapterCapabilities(
    text=True,
    title=False,
    replies="native",
    threads="fallback",
    reactions="unsupported",
    edits="unsupported",
    deletes="unsupported",
    attachments=True,
    metadata_fields=False,
    store_and_forward=True,
    direct_messages=True,
    channels=True,
    identity_encryption=False,
    presence=False,
    topic_rooms=True,
    mesh_routing=False,
    priority_delivery=False,
)


# Native terminal observations are retained in the journal before reporting
# them, so a feedback retry never depends on the message still existing.
_NATIVE_TERMINAL_STATES = {24: "native_failed", 26: "smtp_accepted", 28: "read"}

#: Sentinel returned when a native blob file cannot be read at all.
_MISSING_BLOB = object()

#: Paced native-download attempts one stuck item gets before the item turns
#: terminal: its media admits descriptor-only as ``content_missing`` and the
#: conversation cursor advances past it. Both paced retries and outright
#: rejected requests consume the budget.
DOWNLOAD_ATTEMPT_BUDGET = 3

#: How long a shutdown-cancelled staging await may keep the flush loop
#: waiting for its worker before the scratch file's discard is deferred
#: to a late cleanup task. A stalled write must not hold adapter shutdown
#: (and with it native teardown and profile-lease release) indefinitely.
STAGING_CLEANUP_WAIT_SECONDS = 5.0


def validate_payload(
    result: RenderingResult, config: ChatmailConfig
) -> tuple[int, str, str | None, str | None, str | None, AttachmentDescriptor | None]:
    """Validate the complete rendered claim before durable attempt admission."""
    payload = result.payload
    if result.target_adapter != config.adapter_id or not isinstance(payload, Mapping):
        raise AdapterPermanentError("Invalid Chatmail delivery target or payload")
    try:
        conversation = config.destination(result.target_channel)
    except ValueError:
        raise AdapterPermanentError("Unconfigured Chatmail destination") from None
    descriptor = None
    if ATTACHMENT_PAYLOAD_KEY in payload:
        try:
            descriptor = AttachmentDescriptor.from_payload(
                payload[ATTACHMENT_PAYLOAD_KEY]
            )
        except AttachmentDescriptorError:
            raise AdapterPermanentError(
                "Invalid rendered Chatmail attachment descriptor"
            ) from None
        if not descriptor.retained:
            raise AdapterPermanentError(
                "Chatmail attachment delivery requires retained content"
            )
    text = payload.get("text")
    if (
        type(payload.get("chat_id")) is not int
        or payload["chat_id"] != conversation
        or not {"chat_id", "text"} <= set(payload)
        or set(payload)
        - {
            "chat_id",
            "text",
            "override_sender_name",
            "reply_native_ref",
            "reply_fallback_text",
            ATTACHMENT_PAYLOAD_KEY,
        }
        or not plain_text(text)
        or (descriptor is None and not text.strip())
        or len(text.encode("utf-8")) > config.max_text_bytes
    ):
        raise AdapterPermanentError("Invalid rendered Chatmail addressing or text")
    override = payload.get("override_sender_name")
    if "override_sender_name" in payload and (
        not config.native_sender_attribution or not sender_name(override)
    ):
        raise AdapterPermanentError("Invalid rendered Chatmail sender attribution")
    reply_ref = payload.get("reply_native_ref")
    reply_fallback = payload.get("reply_fallback_text")
    if (reply_ref is None) != (reply_fallback is None):
        raise AdapterPermanentError("Chatmail reply target and fallback must be paired")
    if reply_ref is not None and (
        not plain_text(reply_ref)
        or not reply_ref
        or not plain_text(reply_fallback)
        or not reply_fallback.strip()
        or len(reply_fallback.encode("utf-8")) > config.max_text_bytes
    ):
        raise AdapterPermanentError("Invalid rendered Chatmail native reply")
    return (
        conversation,
        text,
        override if isinstance(override, str) else None,
        reply_ref if isinstance(reply_ref, str) else None,
        reply_fallback if isinstance(reply_fallback, str) else None,
        descriptor,
    )


#: Stable suffixes for descriptors that carry no filename, keyed by the
#: validated MIME type; unknown types keep a neutral binary name rather
#: than the extensionless scratch name native would otherwise derive.
_MIME_FALLBACK_SUFFIXES = {
    "application/json": ".json",
    "application/octet-stream": ".bin",
    "application/pdf": ".pdf",
    "application/zip": ".zip",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "audio/wav": ".wav",
    "image/gif": ".gif",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "text/html": ".html",
    "text/plain": ".txt",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
}


def _fallback_filename(mime_type: str | None) -> str:
    """Derive a stable native filename when the descriptor has none."""
    suffix = _MIME_FALLBACK_SUFFIXES.get(mime_type or "", ".bin")
    return f"chatmail-attachment{suffix}"


#: Canonical attachment kinds mapped to the native send draft's view types.
_SEND_VIEWTYPES = {
    "image": "Image",
    "audio": "Audio",
    "video": "Video",
    "file": "File",
}


def _stage_file(state_dir: str, data: bytes) -> str:
    """Write one attachment attempt's bytes to a private scratch file."""
    handle, path = tempfile.mkstemp(prefix="chatmail-send-", dir=state_dir)
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(data)
    except BaseException:
        _discard_file(path)
        raise
    return path


async def _release_after_read(
    read_task: asyncio.Future[Any],
    permit_cm: contextlib.AbstractAsyncContextManager[None],
) -> None:
    """Release one transfer permit only after its stalled read stops.

    ``wait_for`` cancellation does not stop an already-running worker, so
    the deadline error returns immediately while this reaper keeps the
    permit held until the actual read finishes. The concurrency limit
    therefore still counts the read that is still running, and no
    replacement read can start in its place.
    """
    try:
        await read_task
    except Exception:  # nosec B110 - the stalled result is discarded
        pass
    finally:
        await permit_cm.__aexit__(None, None, None)


async def _discard_after_staging(staging: asyncio.Future[str]) -> None:
    """Discard one scratch file once its stalled staging worker stops."""
    try:
        path = await asyncio.shield(staging)
    except Exception:  # nosec B110 - a failed staging wrote no cleanup target
        return
    await asyncio.to_thread(_discard_file, path)


def _discard_file(path: str) -> None:
    with contextlib.suppress(OSError):
        os.unlink(path)


def _sweep_staged_files(state_dir: str) -> None:
    """Remove scratch files orphaned between staging and the native send."""
    try:
        entries = list(os.scandir(state_dir))
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith("chatmail-send-"):
            _discard_file(entry.path)


def _open_journal(state_dir: str, scope: str) -> Journal:
    """Construct the durable queue as a to_thread-friendly callable."""
    return Journal(state_dir, scope)


class ChatmailAdapter(AdapterContract):
    platform = "chatmail"
    role = AdapterRole.HYBRID

    def __init__(
        self,
        config: ChatmailConfig,
        *,
        session_factory: Callable[[ChatmailConfig], ChatmailSession] = ChatmailSession,
    ) -> None:
        super().__init__()
        self.config = config.validate()
        self.adapter_id = config.adapter_id
        self._capabilities = replace(CAPABILITIES, max_text_bytes=config.max_text_bytes)
        self.ctx: AdapterContext | None = None
        self.session: ChatmailSession | None = None
        self.journal: Journal | None = None
        self.codec: ChatmailCodec | None = None
        self._session_factory: Callable[[ChatmailConfig], ChatmailSession] = (
            session_factory
        )
        self._task: asyncio.Task[None] | None = None
        self._state = "unknown"
        self._health_epoch = 0
        self._health_active = False
        self._reported_health: str | None = None
        self._profile = ""
        self._cursors: dict[int, int] = {}
        self._recovery_heads: dict[int, int] = {}
        self._stopping = False
        self._failed_ingress = 0
        self._reconnects = 0
        self._download_requests: dict[tuple[int, int], float] = {}
        # Attempt counts survive session replacement: the native Failure
        # history of a pending item is real. Entries clear when the item
        # completes or turns terminal.
        self._download_failures: dict[tuple[int, int], int] = {}
        # Late staging workers whose scratch file is discarded only once
        # the bounded shutdown cleanup wait gave up on them.
        self._late_cleanups: set[asyncio.Task[None]] = set()
        # Reapers that keep a transfer permit held while a stalled blob
        # read drains past its deadline. Strong references only: asyncio
        # keeps weak ones and would drop a running task.
        self._stalled_transfers: set[asyncio.Task[None]] = set()

    async def start(self, ctx: AdapterContext) -> None:
        if self.session is not None:
            raise RuntimeError("Chatmail adapter is started")
        if (
            not self.config.chats
            or not self.config.accounts_dir
            or not self.config.state_dir
        ):
            raise AdapterPermanentError(
                "Chatmail requires a prepared profile and configured chat IDs"
            )
        if any(
            getattr(ctx, name) is None
            for name in (
                "admit_inbound",
                "load_checkpoint",
                "commit_checkpoint",
                "report_delivery_feedback",
            )
        ):
            raise AdapterPermanentError(
                "Chatmail requires durable admission, checkpoints and delivery feedback"
            )
        if ctx.adapter_id != self.adapter_id:
            raise AdapterPermanentError("Chatmail context adapter identity differs")
        self._health_epoch += 1
        health_epoch = self._health_epoch
        self._health_active = False
        self._reported_health = None
        self.ctx = ctx
        self._mark_started(ctx)
        self._stopping = False
        self._set_state("starting")
        try:
            await self._connect()
            self.journal = await asyncio.to_thread(
                _open_journal, self.config.state_dir, self._profile
            )
            await asyncio.to_thread(_sweep_staged_files, self.config.state_dir)
            self._health_active = True
            # Keep failure reporting available, but wait for native connectivity
            # before publishing an account-readiness observation.
            self._task = asyncio.create_task(
                self._run(), name=f"chatmail:{self.adapter_id}"
            )
            self._task.add_done_callback(
                lambda task: self._native_task_done(task, health_epoch)
            )
        except BaseException:
            await self.stop()
            self._set_state("failed")
            raise

    async def _connect(self) -> None:
        session = self._session_factory(self.config)
        self.session = session
        await session.start()
        account = self.config.account_id
        await session.call("stop_io_for_all_accounts")
        ctx = self.ctx
        if ctx is None or ctx.load_checkpoint is None:
            raise AdapterPermanentError("Chatmail durable checkpoints are unavailable")
        load_checkpoint = ctx.load_checkpoint
        if account not in await session.call(
            "get_all_account_ids"
        ) or not await session.call("is_configured", account):
            raise AdapterPermanentError("The selected Chatmail account is unconfigured")
        blob_dir = await session.call("get_blob_dir", account)
        if not isinstance(blob_dir, str) or not blob_dir:
            raise AdapterPermanentError("Chatmail profile identity is unavailable")
        profile = Path(blob_dir).parent.name
        if self._profile and profile != self._profile:
            raise AdapterPermanentError(
                "Chatmail native profile changed during recovery"
            )
        self._profile = profile
        # Keep the previous snapshot intact until every native conversation is
        # validated and network I/O is successfully re-enabled.
        cursors: dict[int, int] = {}
        recovery_heads: dict[int, int] = {}
        conversation_facts: dict[int, dict[str, object]] = {}
        for conversation in self.config.chats:
            info = await session.call("get_basic_chat_info", account, conversation)
            if (
                info.get("isContactRequest") is not False
                or info.get("isDeviceChat") is not False
                or info.get("isSelfTalk") is not False
                or info.get("chatType") not in {"Group", "Single"}
            ):
                raise AdapterPermanentError(
                    "Chatmail destinations must be accepted groups or direct conversations with other contacts"
                )
            # Validated native conversation facts join every admitted event.
            facts = chat_facts(info)
            if facts:
                conversation_facts[conversation] = facts
            members = await session.call("get_chat_contacts", account, conversation)
            if not any(type(member) is int and member > 9 for member in members):
                raise AdapterPermanentError(
                    "Chatmail conversations require at least one other contact"
                )
            stream = f"chatmail:{account}:{conversation}"
            checkpoint = await load_checkpoint(stream)
            ids = await session.call(
                "get_message_ids", account, conversation, False, False
            )
            recovery_heads[conversation] = max(ids, default=0)
            if checkpoint is None:
                # I/O is stopped while first-use baselines are established.
                cursors[conversation] = max(ids, default=0)
                await self._checkpoint(
                    conversation, cursors[conversation], update_cursor=False
                )
            else:
                try:
                    metadata = json.loads(checkpoint.metadata_json)
                    cursor = int(checkpoint.cursor)
                except (ValueError, TypeError):
                    raise AdapterPermanentError(
                        "Invalid Chatmail ingress checkpoint"
                    ) from None
                if metadata != {"profile_id": profile} or cursor < 0:
                    raise AdapterPermanentError(
                        "Chatmail checkpoint belongs to a different native profile"
                    )
                cursors[conversation] = cursor
        await session.call("start_io", account)
        self.codec = ChatmailCodec(self.config, profile, chat_facts=conversation_facts)
        self._cursors = cursors
        self._recovery_heads = recovery_heads
        self._download_requests.clear()
        session.wake.set()

    async def _resolve_attachment(
        self, snapshot: Mapping[str, Any], event: Any
    ) -> tuple[Any, InboundAttachmentContent | None]:
        """Resolve one decoded media event under the runtime attachment seam.

        Returns the event to admit together with verified bytes, or rewrites
        the payload to an explicit unavailable descriptor when bytes cannot
        be supplied. Transient transfer failures raise so the cursor stays
        pending; missing native blobs record ``content_missing`` and admit.
        """
        descriptor = self._pending_descriptor(event)
        if descriptor is None:
            return event, None
        seam = self.ctx.attachments if self.ctx is not None else None
        if seam is None:
            return attachment_unavailable(event, "policy_disabled"), None
        if not seam.policy.enabled:
            return attachment_unavailable(event, "policy_disabled"), None
        cap = seam.policy.max_attachment_bytes
        declared = descriptor.size_bytes
        if type(declared) is int and declared > cap:
            return attachment_unavailable(event, "oversized"), None
        permit_cm = seam.permits.acquire()
        held = False
        try:
            await permit_cm.__aenter__()
            held = True
            read_task = asyncio.ensure_future(
                asyncio.to_thread(
                    self._read_attachment_bytes, snapshot.get("file"), cap
                )
            )
            try:
                data = await asyncio.wait_for(
                    asyncio.shield(read_task),
                    seam.policy.transfer_timeout_seconds,
                )
            except TimeoutError:
                # The deadline cancels the waiter, not the worker thread.
                # Transfer the held permit to a reaper that releases it only
                # once the actual read stops: the concurrency limit keeps
                # counting the stalled read and no replacement read starts
                # while it is still active.
                held = False
                self._reap_after_read(read_task, permit_cm)
                raise RuntimeError(
                    "Chatmail attachment transfer exceeded the deadline"
                ) from None
            except asyncio.CancelledError:
                # A shutdown cancellation also leaves the shielded worker
                # running: hand it the permit exactly as on deadline so the
                # concurrency limit keeps counting the active read across
                # an adapter restart, then propagate the cancellation.
                held = False
                self._reap_after_read(read_task, permit_cm)
                raise
        finally:
            if held:
                await permit_cm.__aexit__(None, None, None)
        if data is None:
            return attachment_unavailable(event, "oversized"), None
        if data is _MISSING_BLOB:
            return attachment_unavailable(event, "content_missing"), None
        return event, InboundAttachmentContent(
            data=data,
            declared_size=declared if type(declared) is int else None,
        )

    def _reap_after_read(self, read_task: asyncio.Future[Any], permit_cm: Any) -> None:
        """Hand one held permit to a reaper until the actual read stops."""
        reaper = asyncio.ensure_future(_release_after_read(read_task, permit_cm))
        reaper.add_done_callback(self._stalled_transfers.discard)
        self._stalled_transfers.add(reaper)

    @staticmethod
    def _pending_descriptor(event: Any) -> AttachmentDescriptor | None:
        """Return the retention-pending descriptor of a decoded media event."""
        if event.event_kind != "message.file":
            return None
        try:
            return declared_descriptor_from_event_payload(event.payload)
        except AttachmentDescriptorError:
            # Already resolved to a complete unavailable fact by decode.
            return None

    def _read_attachment_bytes(self, path: Any, cap: int) -> Any:
        """Read at most *cap* bytes from one native blob.

        ``None`` means the file exceeds the cap; ``_MISSING_BLOB`` means it
        is unreadable. Runs off the event loop while holding a permit.
        """
        if not isinstance(path, str) or not path:
            return _MISSING_BLOB
        try:
            with open(path, "rb") as handle:
                data = handle.read(cap + 1)
        except OSError:
            return _MISSING_BLOB
        return None if len(data) > cap else data

    async def _checkpoint(
        self, conversation: int, cursor: int, *, update_cursor: bool = True
    ) -> None:
        ctx = self.ctx
        if ctx is None or ctx.commit_checkpoint is None:
            raise AdapterPermanentError("Chatmail durable checkpoints are unavailable")
        await ctx.commit_checkpoint(
            f"chatmail:{self.config.account_id}:{conversation}",
            str(cursor),
            json.dumps({"profile_id": self._profile}),
        )
        if update_cursor:
            self._cursors[conversation] = cursor

    async def _scan(self) -> None:
        first_error: Exception | None = None
        for conversation in self.config.chats:
            try:
                await self._scan_chat(conversation)
            except RpcCallError:
                # A rejected lookup/download does not invalidate the process.
                # Re-enumerate on the next interval; other chats still progress.
                if first_error is None:
                    first_error = RuntimeError(
                        "Chatmail conversation scan was rejected"
                    )
            except (asyncio.CancelledError, SessionError, AdapterPermanentError):
                raise
            except Exception as exc:
                # A failed durable admission/checkpoint must not prevent the
                # other configured chats from making forward progress.
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error

    def _provenance(self, conversation: int, message_id: int) -> IngressProvenance:
        """Classify one inbound ID against its conversation's recovery head."""
        return (
            "recovered" if message_id <= self._recovery_heads[conversation] else "live"
        )

    async def _scan_chat(self, conversation: int) -> None:
        session = self.session
        codec = self.codec
        ctx = self.ctx
        if session is None or codec is None or ctx is None:
            raise SessionError("Chatmail native session is unavailable")
        ids = await session.call(
            "get_message_ids", self.config.account_id, conversation, False, False
        )
        pending = sorted(i for i in ids if i > self._cursors[conversation])
        if len(pending) > 32:
            session.wake.set()
        for message_id in pending[:32]:
            snapshot = await session.call(
                "get_message", self.config.account_id, message_id
            )
            if snapshot.get("chatId") != conversation:
                raise SessionError(
                    "Chatmail message changed conversation during admission"
                )
            # A partial text or media message may become complete using the
            # same native ID. Keep its cursor pending rather than lose it.
            if (
                snapshot.get("viewType") == "Text"
                or snapshot.get("viewType") in MEDIA_VIEW_TYPES
            ):
                download = snapshot.get("downloadState")
                if download == "Undecipherable":
                    # Native content is terminally unreadable; do not block
                    # newer items forever waiting for an impossible download.
                    self._download_requests.pop((conversation, message_id), None)
                    self._download_failures.pop((conversation, message_id), None)
                    await self._checkpoint(conversation, message_id)
                    continue
                if download != "Done":
                    # Available content needs an explicit native download. A
                    # successful request produces a MsgsChanged notification;
                    # never spin on every poll while it is in flight.
                    key = (conversation, message_id)
                    now = monotonic()
                    if download in {"Available", "Failure"} and (
                        key not in self._download_requests
                        or (
                            download == "Failure"
                            and now >= self._download_requests[key]
                        )
                    ):
                        if (
                            self._download_failures.get(key, 0)
                            >= DOWNLOAD_ATTEMPT_BUDGET
                        ):
                            # The paced retry budget is exhausted: the native
                            # download never completes, whether every attempt
                            # failed on its own or native refused the request
                            # outright. A media item admits descriptor-only
                            # with the honest content_missing fact; a text
                            # item advances without admission rather than
                            # fabricate partial content. Either way the
                            # cursor no longer waits on it.
                            self._download_requests.pop(key, None)
                            event = codec.decode(
                                snapshot,
                                timestamp=ctx.clock(),
                                exhausted_reason="content_missing",
                            )
                            if event is not None:
                                provenance = self._provenance(conversation, message_id)
                                await self.admit_inbound(
                                    event, provenance, attachment=None
                                )
                            else:
                                # No admission recorded this drop: without its
                                # content, a text item has no admissible facts.
                                # Keep the identity; never content or paths.
                                ctx.logger.warning(
                                    "chatmail download budget exhausted; message "
                                    "%s in chat %s was skipped without admission",
                                    message_id,
                                    conversation,
                                )
                            await self._checkpoint(conversation, message_id)
                            # The budget clears only once the terminal
                            # checkpoint is durable: a persistence retry can
                            # then repeat admission with the same canonical
                            # identity without restarting native downloads.
                            self._download_failures.pop(key, None)
                            await asyncio.sleep(0)
                            continue
                        # Retry failed native downloads without a wakeup-driven
                        # busy loop. InProgress remains owned by native core.
                        # Charge at most one slot per paced retry. A rejected
                        # RPC can leave the same Failure snapshot in place.
                        counted = download == "Failure"
                        if counted:
                            self._download_failures[key] = (
                                self._download_failures.get(key, 0) + 1
                            )
                        self._download_requests[key] = (
                            now + self.config.poll_interval_seconds
                        )
                        try:
                            await session.call(
                                "download_full_message",
                                self.config.account_id,
                                message_id,
                            )
                        except RpcCallError:
                            # Native can refuse the request without starting a
                            # download or changing the snapshot state, so the
                            # rejection must consume budget itself: otherwise
                            # a persistently rejected item re-requests on
                            # every poll and blocks newer messages in its
                            # chat forever. No request is in flight; the scan
                            # error makes the runtime wait one polling
                            # interval before retrying. A Failure snapshot
                            # already counted this interaction above.
                            if not counted:
                                self._download_failures[key] = (
                                    self._download_failures.get(key, 0) + 1
                                )
                            self._download_requests.pop(key, None)
                            raise RuntimeError(
                                "Chatmail download was rejected"
                            ) from None
                    break
                self._download_requests.pop((conversation, message_id), None)
                self._download_failures.pop((conversation, message_id), None)
            event = codec.decode(snapshot, timestamp=ctx.clock())
            if event is not None:
                event, attachment = await self._resolve_attachment(snapshot, event)
                try:
                    provenance = self._provenance(conversation, message_id)
                    await self.admit_inbound(event, provenance, attachment=attachment)
                except Exception:
                    self._failed_ingress += 1
                    raise
            # Unsupported controls/media do not enter message history.
            # Admission and checkpoint failures leave this ID retryable.
            await self._checkpoint(conversation, message_id)
            await asyncio.sleep(0)

    async def deliver(self, result: RenderingResult) -> AdapterHandoffResult:
        """Admit one validated attempt, reply target included, to the journal."""
        (
            conversation,
            text,
            override,
            reply_ref,
            reply_fallback,
            descriptor,
        ) = validate_payload(result, self.config)
        provenance = result.attempt_provenance
        if self.ctx is None:
            raise AdapterSendError("Chatmail adapter is not accepting deliveries")
        if provenance is None or self.ctx.report_delivery_feedback is None:
            raise AdapterPermanentError(
                "Deferred Chatmail delivery requires attempt provenance and feedback"
            )
        if (
            provenance.event_id,
            provenance.target_adapter,
            provenance.target_channel,
        ) != (result.event_id, result.target_adapter, result.target_channel):
            raise AdapterPermanentError(
                "Chatmail attempt provenance contradicts its delivery target"
            )
        if (
            self._stopping
            or self.journal is None
            or self._task is None
            or self._task.done()
        ):
            raise AdapterSendError("Chatmail adapter is not accepting deliveries")
        attachment = None
        if descriptor is not None:
            attachment = await self._stage_attachment(result, descriptor)
        permit_cm: contextlib.AbstractAsyncContextManager[None] | None = None
        held = False
        if attachment is not None:
            seam = self.ctx.attachments
            if seam is None:
                raise AdapterSendError(
                    "Chatmail attachment transfer seam is unavailable",
                    retry_after_seconds=self.config.poll_interval_seconds,
                )
            # The enqueue materializes the journaled blob again: a repeat
            # delivery compares the full stored bytes against the queued
            # row, so it re-enters the same runtime-wide concurrency gate
            # the staging load used. No deadline applies to the local
            # journal write.
            permit_cm = seam.permits.acquire()
            try:
                await permit_cm.__aenter__()
            except AttachmentTransferPermitTimeoutError:
                raise AdapterSendError(
                    "Chatmail attachment transfer permit is unavailable",
                    retry_after_seconds=self.config.poll_interval_seconds,
                ) from None
            held = True
        try:
            enqueue_task = asyncio.ensure_future(
                asyncio.to_thread(
                    self.journal.enqueue,
                    provenance,
                    conversation,
                    text,
                    self.config.max_pending,
                    override,
                    reply_ref,
                    reply_fallback,
                    attachment,
                )
            )
            try:
                await asyncio.shield(enqueue_task)
            except asyncio.CancelledError:
                if permit_cm is not None:
                    # A shutdown cancellation leaves the enqueue comparison
                    # draining in its worker: hand the held permit to the
                    # same reaper the staging wait uses, so the cap keeps
                    # counting the write until it stops, then propagate.
                    held = False
                    self._reap_after_read(enqueue_task, permit_cm)
                raise
        except PendingLimitError:
            raise AdapterSendError(
                "Chatmail durable queue is full",
                retry_after_seconds=self.config.poll_interval_seconds,
            ) from None
        finally:
            if permit_cm is not None and held:
                await permit_cm.__aexit__(None, None, None)
        if self.session is not None:
            self.session.wake.set()
        return AdapterHandoffResult(
            disposition="deferred",
            confirmation_level="local_queue",
            native_channel_id=result.target_channel,
            note="Retained in the private Chatmail queue; SMTP handoff is pending",
        )

    async def _stage_attachment(
        self, result: RenderingResult, descriptor: AttachmentDescriptor
    ) -> tuple[str | None, str | None, str | None, bytes]:
        """Load retained bytes under the runtime seam for durable staging.

        The runtime-wide transfer permit bounds concurrency and the policy
        deadline bounds the load; content that storage cannot return
        verifiably fails permanently instead of degrading the message.
        """
        ctx = self.ctx
        seam = ctx.attachments if ctx is not None else None
        if seam is None:
            raise AdapterPermanentError(
                "Chatmail attachment delivery requires the runtime attachment seam"
            )
        if not seam.policy.enabled:
            raise AdapterPermanentError("Chatmail attachment policy is disabled")
        cap = seam.policy.max_attachment_bytes
        if type(descriptor.size_bytes) is int and descriptor.size_bytes > cap:
            raise AdapterPermanentError(
                "Chatmail attachment exceeds the configured attachment budget"
            )
        # Only a validated retained reference loads bytes; a descriptor
        # without one fails closed instead of manufacturing a reference.
        content_ref = descriptor.content_ref
        if not isinstance(content_ref, str):
            raise AdapterPermanentError(
                "Chatmail attachment delivery requires a retained content reference"
            )
        permit_cm = seam.permits.acquire()
        held = False
        try:
            try:
                await permit_cm.__aenter__()
            except AttachmentTransferPermitTimeoutError:
                raise AdapterSendError(
                    "Chatmail attachment transfer permit is unavailable",
                    retry_after_seconds=self.config.poll_interval_seconds,
                ) from None
            held = True
            read_task = asyncio.ensure_future(
                seam.content.load_for_event(result.event_id, content_ref)
            )
            try:
                stored = await asyncio.wait_for(
                    asyncio.shield(read_task),
                    seam.policy.transfer_timeout_seconds,
                )
            except TimeoutError:
                # The deadline cancels the waiter, not the load: hand the
                # held permit to a reaper that releases it once the actual
                # load stops, so the cap keeps counting the stalled transfer.
                held = False
                self._reap_after_read(read_task, permit_cm)
                raise AdapterSendError(
                    "Chatmail attachment transfer exceeded the deadline"
                ) from None
            except asyncio.CancelledError:
                # A shutdown cancellation also leaves the load running:
                # hand it the permit exactly as on deadline, then propagate.
                held = False
                self._reap_after_read(read_task, permit_cm)
                raise
            except AttachmentContentUnavailableError:
                raise AdapterPermanentError(
                    "Chatmail attachment content is unavailable"
                ) from None
        finally:
            if held:
                await permit_cm.__aexit__(None, None, None)
        if stored.size_bytes > cap:
            raise AdapterPermanentError(
                "Chatmail attachment exceeds the configured attachment budget"
            )
        return (descriptor.kind, descriptor.filename, descriptor.mime_type, stored.data)

    async def _load_journaled_bytes(
        self, journal: Journal, identity: str
    ) -> tuple[bytes | None, str | None]:
        """Load one queued attempt's blob under the runtime transfer seam.

        Core's permit doctrine bounds every full-blob read: the journaled
        copy re-reads the complete bytes at flush time, so it re-enters the
        same runtime-wide concurrency gate and policy deadline the
        delivery-time load used. Text-only rows never touch the seam.

        Refuse missing or over-budget journal data before native submission.
        A file attempt must never silently turn into a caption-only send.
        """
        seam = self.ctx.attachments if self.ctx is not None else None
        if seam is None or not seam.policy.enabled:
            raise AdapterSendError(
                "Chatmail attachment transfer seam is unavailable",
                retry_after_seconds=self.config.poll_interval_seconds,
            )
        permit_cm = seam.permits.acquire()
        held = False
        try:
            try:
                await permit_cm.__aenter__()
            except AttachmentTransferPermitTimeoutError:
                raise AdapterSendError(
                    "Chatmail attachment transfer permit is unavailable",
                    retry_after_seconds=self.config.poll_interval_seconds,
                ) from None
            held = True
            read_task = asyncio.ensure_future(
                asyncio.to_thread(journal.file_data, identity)
            )
            try:
                data = await asyncio.wait_for(
                    asyncio.shield(read_task),
                    seam.policy.transfer_timeout_seconds,
                )
            except TimeoutError:
                held = False
                self._reap_after_read(read_task, permit_cm)
                raise AdapterSendError(
                    "Chatmail attachment transfer exceeded the deadline"
                ) from None
            except asyncio.CancelledError:
                held = False
                self._reap_after_read(read_task, permit_cm)
                raise
        finally:
            if held:
                await permit_cm.__aexit__(None, None, None)
        if data is None:
            return None, "attachment_missing"
        if len(data) > seam.policy.max_attachment_bytes:
            return None, "oversized"
        return data, None

    def _defer_staging_discard(self, staging: asyncio.Future[str]) -> None:
        """Discard one scratch file after its late staging worker stops."""
        late = asyncio.ensure_future(_discard_after_staging(staging))
        late.add_done_callback(self._late_cleanups.discard)
        self._late_cleanups.add(late)

    def _reply_id(self, reference: str) -> int | None:
        """Parse a profile-scoped local message ID without accepting aliases."""
        prefix = f"{self._profile}:"
        if not reference.startswith(prefix):
            return None
        value = reference[len(prefix) :]
        if (
            not 1 <= len(value) <= 10
            or not value.isascii()
            or not value.isdecimal()
            or value.startswith("0")
        ):
            return None
        number = int(value)
        return number if 10 <= number <= 4_294_967_295 else None

    async def _flush(self) -> None:
        """Submit journaled attempts under the uncertainty fence.

        Each queued reply re-verifies its native quote target against the
        active profile and exact chat before the persisted ``submitting``
        marker; an unusable target sends the retained readable fallback.
        """
        session = self.session
        journal = self.journal
        ctx = self.ctx
        report = ctx.report_delivery_feedback if ctx is not None else None
        if session is None or journal is None or ctx is None or report is None:
            raise AdapterSendError("Chatmail adapter is not accepting deliveries")
        for row in await asyncio.to_thread(journal.rows):
            provenance = journal.provenance(row)
            feedback: DeferredHandoffCompleted | DeferredHandoffFailed
            if row["status"] == "queued":
                # No native handoff has occurred yet. Check deterministically
                # before committing a potentially-uncertain submission claim.
                rejected = row["chat"] not in self.config.chats
                if not rejected:
                    members = await session.call(
                        "get_chat_contacts", self.config.account_id, row["chat"]
                    )
                    rejected = not any(
                        type(member) is int and member > 9 for member in members
                    )
                if rejected:
                    await asyncio.to_thread(journal.update, row["identity"], "rejected")
                    row["status"] = "rejected"
                else:
                    # Native local IDs may be recycled in another profile/chat.
                    # Verify existence and conversation ownership while still
                    # unreserved. If it disappeared, use the immutable readable
                    # fallback prepared during rendering instead of guessing.
                    quote_id = None
                    body = row["body"]
                    reference = row["reply_ref"]
                    if reference is not None:
                        candidate = self._reply_id(reference)
                        if row["fallback_body"] is None:
                            raise AdapterPermanentError(
                                "Chatmail queued reply fallback is missing"
                            )
                        quoted = None
                        if candidate is not None:
                            try:
                                quoted = await session.call(
                                    "get_message", self.config.account_id, candidate
                                )
                            except RpcCallError:
                                pass
                        if (
                            isinstance(quoted, Mapping)
                            and type(quoted.get("id")) is int
                            and quoted["id"] == candidate
                            and quoted.get("chatId") == row["chat"]
                        ):
                            quote_id = candidate
                        else:
                            body = row["fallback_body"]
                    staged = None
                    staging = None
                    data = None
                    refused = None
                    if row["file_kind"] is not None:
                        data, refused = await self._load_journaled_bytes(
                            journal, row["identity"]
                        )
                    # Text-only rows never read a staged blob.
                    if refused is not None:
                        # An unusable attachment never degrades the message to
                        # a bare caption nor sends over-cap bytes: the queued
                        # attempt turns terminal through the existing feedback
                        # path instead of reaching native.
                        await asyncio.to_thread(
                            journal.update, row["identity"], refused
                        )
                        row["status"] = refused
                    else:
                        try:
                            if data is not None:
                                # Stage before the uncertain-submission marker: a
                                # staging failure has not reached the native send,
                                # so the attempt stays cleanly retryable. The
                                # await is shielded so a shutdown cancellation can
                                # still observe the worker's eventual path.
                                staging = asyncio.ensure_future(
                                    asyncio.to_thread(
                                        _stage_file, self.config.state_dir, data
                                    )
                                )
                                staged = await asyncio.shield(staging)
                            await asyncio.to_thread(
                                journal.update, row["identity"], "submitting"
                            )
                            # Commit the claim immediately before invoking native send.
                            # A crash or RPC rejection after this point is uncertain.
                            message = {"text": body}
                            if quote_id is not None:
                                message["quotedMessageId"] = quote_id
                            if row["sender_override"] is not None:
                                message["overrideSenderName"] = row["sender_override"]
                            if staged is not None:
                                viewtype = _SEND_VIEWTYPES.get(row["file_kind"])
                                if viewtype is not None:
                                    message["viewtype"] = viewtype
                                if row["file_name"]:
                                    message["filename"] = row["file_name"]
                                else:
                                    # A descriptor without a filename would send the
                                    # extensionless scratch name; derive a stable
                                    # name from the validated MIME type instead.
                                    message["filename"] = _fallback_filename(
                                        row["file_mime"]
                                    )
                                message["file"] = staged
                            message_id = await session.call(
                                "send_msg",
                                self.config.account_id,
                                row["chat"],
                                message,
                            )
                            # Persist the completed send before the cleanup
                            # awaits: a cancellation during cleanup must not
                            # bury a finished submission as uncertain.
                            if type(message_id) is not int or message_id <= 9:
                                raise SessionError(
                                    "Chatmail returned an invalid queued message ID"
                                )
                            await asyncio.to_thread(
                                journal.update, row["identity"], "pending", message_id
                            )
                            row["status"], row["native"] = "pending", message_id
                        except RpcCallError:
                            session.wake.set()
                            continue
                        finally:
                            if staging is not None and staged is None:
                                # Shutdown cancelled the staging await, but the
                                # worker still writes the scratch file: keep the
                                # wait bounded so a stalled write cannot hold
                                # adapter shutdown (and with it native teardown
                                # and profile-lease release) indefinitely. A late
                                # completion still discards the file.
                                try:
                                    staged = await asyncio.wait_for(
                                        asyncio.shield(staging),
                                        STAGING_CLEANUP_WAIT_SECONDS,
                                    )
                                except TimeoutError:
                                    self._defer_staging_discard(staging)
                                except Exception:
                                    staged = None
                            if staged is not None:
                                # The native send copies the file into its own
                                # blob store before the RPC returns; any earlier
                                # failure must not leave plaintext bytes behind.
                                await asyncio.to_thread(_discard_file, staged)
            if row["status"] == "pending":
                try:
                    snapshot = await session.call(
                        "get_message", self.config.account_id, row["native"]
                    )
                except RpcCallError:
                    await asyncio.to_thread(
                        journal.update, row["identity"], "abandoned"
                    )
                    session.wake.set()
                    continue
                if (
                    snapshot.get("id"),
                    snapshot.get("chatId"),
                    snapshot.get("fromId"),
                ) != (row["native"], row["chat"], 1):
                    raise AdapterPermanentError(
                        "Chatmail queued message identity does not match its attempt"
                    )
                terminal_state = _NATIVE_TERMINAL_STATES.get(snapshot.get("state"))
                if terminal_state is None:
                    continue
                await asyncio.to_thread(
                    journal.update, row["identity"], terminal_state, row["native"]
                )
                row["status"] = terminal_state

            if row["status"] == "rejected":
                feedback = DeferredHandoffFailed(
                    attempt_provenance=provenance,
                    outcome="permanent_failed",
                    error="Chatmail destination is not configured or has no eligible contacts",
                )
            elif row["status"] == "expired":
                feedback = DeferredHandoffFailed(
                    attempt_provenance=provenance,
                    outcome="abandoned",
                    error="Chatmail queued attempt expired before native submission; message was not sent",
                )
            elif row["status"] == "oversized":
                feedback = DeferredHandoffFailed(
                    attempt_provenance=provenance,
                    outcome="permanent_failed",
                    error=(
                        "Chatmail attachment exceeds the currently configured "
                        "budget; the queued message was not sent"
                    ),
                )
            elif row["status"] == "attachment_missing":
                feedback = DeferredHandoffFailed(
                    attempt_provenance=provenance,
                    outcome="permanent_failed",
                    error=(
                        "Chatmail staged attachment bytes are unavailable; "
                        "the queued message was not sent"
                    ),
                )
            elif row["status"] in {"submitting", "abandoned"}:
                feedback = DeferredHandoffFailed(
                    attempt_provenance=provenance,
                    outcome="abandoned",
                    error="Native submission outcome is uncertain; inspect Chatmail before resending",
                )
            elif row["status"] in {"smtp_accepted", "read"}:
                # Native evidence is state-differentiated: 26 (OutDelivered)
                # confirms only outgoing-server handoff; recipient delivery
                # and reading remain unconfirmed. 28 (OutMdnRcvd) carries
                # a native MDN read receipt. Neither implies bridge-level
                # confidentiality or relay acceptance.
                note = (
                    "Chatmail reports SMTP acceptance and native delivery; "
                    "reading was confirmed by a native MDN (read receipt)"
                    if row["status"] == "read"
                    else "Chatmail reports acceptance by the outgoing SMTP "
                    "server; recipient delivery and reading are unconfirmed"
                )
                feedback = DeferredHandoffCompleted(
                    attempt_provenance=provenance,
                    handoff=AdapterHandoffResult(
                        disposition="transport_handoff",
                        confirmation_level="remote_service",
                        native_message_id=native_id(self._profile, row["native"]),
                        native_channel_id=str(row["chat"]),
                        note=note,
                    ),
                )
            elif row["status"] == "native_failed":
                feedback = DeferredHandoffFailed(
                    attempt_provenance=provenance,
                    outcome="permanent_failed",
                    error="Chatmail reports terminal native send failure",
                )
            else:
                raise AdapterPermanentError("Unrecognized Chatmail journal state")
            # Older cores return None. The acknowledgement-aware core can
            # explicitly leave persistence unresolved without invalidating the
            # native fact. Let the normal polling loop report that fact again.
            if await report(feedback) != "unconfirmed":
                await asyncio.to_thread(journal.remove, row["identity"])

    async def _run(self) -> None:
        epoch = self._health_epoch
        while not self._stopping:
            session = self.session
            if session is None:
                raise SessionError("Chatmail native session is unavailable")
            try:
                session.wake.clear()
                if not session.alive():
                    raise SessionError("Chatmail native process is unavailable")
                scan_error: Exception | None = None
                try:
                    await self._scan()
                except (asyncio.CancelledError, SessionError, AdapterPermanentError):
                    raise
                except Exception as exc:
                    scan_error = exc
                # Ingress failure must not starve already queued outbound work.
                await self._flush()
                if scan_error is not None:
                    raise scan_error
                connectivity = await session.call(
                    "get_connectivity", self.config.account_id
                )
                self._set_state(
                    "healthy" if connectivity >= 3000 else "degraded", epoch=epoch
                )
                try:
                    await asyncio.wait_for(
                        session.wake.wait(), self.config.poll_interval_seconds
                    )
                except TimeoutError:  # nosec B110 - periodic scan fallback
                    pass
            except asyncio.CancelledError:
                if self._health_active:
                    self._set_state("failed", epoch=epoch)
                raise
            except AdapterPermanentError:
                self._set_state("failed", epoch=epoch)
                return
            except SessionError:
                self._set_state("degraded", epoch=epoch)
                try:
                    await session.stop()
                except Exception:
                    self._set_state("failed", epoch=epoch)
                    return
                await asyncio.sleep(self.config.reconnect_delay_seconds)
                try:
                    await self._connect()
                    self._reconnects += 1
                except AdapterPermanentError:
                    self._set_state("failed", epoch=epoch)
                    return
                except Exception:
                    self._set_state("degraded", epoch=epoch)
                    # A reconnect may fail after stop_io or some cursors have
                    # been loaded. The next attempt must start a fresh session.
                    session = self.session
                    if session is None:
                        raise
                    try:
                        await session.stop()
                    except Exception:
                        self._set_state("failed", epoch=epoch)
                        return
            except Exception:
                # Storage/admission/feedback remains owned by its durable
                # source. Retry without discarding native or queued work.
                self._set_state("degraded", epoch=epoch)
                await asyncio.sleep(self.config.poll_interval_seconds)

    async def stop(self, timeout: float = 5.0) -> None:
        self._health_active = False
        self._health_epoch += 1
        self._reported_health = None
        self._stopping = True
        self._set_state("stopping")
        if self._task is not None:
            task, self._task = self._task, None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self.session is not None:
            session, self.session = self.session, None
            await session.stop(timeout=timeout)
        if self.journal is not None:
            journal, self.journal = self.journal, None
            await asyncio.to_thread(journal.close)
        self._set_state("unknown")

    def diagnostics(self) -> dict[str, Any]:
        """Expose retained health and explicit unknowns without native I/O."""
        return {
            **dict.fromkeys(sorted(COMMON_DIAGNOSTIC_KEYS)),
            "health": self._state,
            "mode": "live",
            "state": self._state,
            "failed_ingress": self._failed_ingress,
            "reconnects": self._reconnects,
            "account_id": self.config.account_id,
            "configured_chats": len(self.config.chats),
        }

    def startup_info(self) -> dict[str, Any]:
        """Report the selected account number and installed RPC client version."""
        return build_startup_info(self.config)

    def _native_task_done(self, task: asyncio.Task[None], epoch: int) -> None:
        """Observe unexpected native-owner exit, including cancellation before first execution."""
        if not self._health_active or epoch != self._health_epoch:
            return
        if task.cancelled() or task.exception() is not None:
            self._set_state("failed", epoch=epoch)

    def _set_state(self, state: str, *, epoch: int | None = None) -> None:
        """Publish existing native-owner observations without adding polling or send authority."""
        if epoch is not None and epoch != self._health_epoch:
            return
        self._state = state
        if (
            not self._health_active
            or self.ctx is None
            or state not in {"healthy", "degraded", "failed"}
        ):
            return
        report = getattr(self.ctx, "report_health", None)
        if report is None or self._reported_health == state:
            return
        try:
            report(self._health_info())
            self._reported_health = state
        except Exception as exc:
            self.ctx.logger.warning(
                "chatmail health notification failed (%s)", type(exc).__name__
            )

    async def health_check(self) -> AdapterInfo:
        """Read the native owner's retained local health without another native call."""
        return self._health_info()

    def _health_info(self) -> AdapterInfo:
        """Use the same native-owner state for explicit probes and reports."""
        return AdapterInfo(
            self.adapter_id,
            self.platform,
            self.role,
            "0.4.0",
            self._capabilities,
            health=self._state,
        )
