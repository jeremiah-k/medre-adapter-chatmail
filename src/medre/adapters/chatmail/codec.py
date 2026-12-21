"""Convert complete native text snapshots into stable canonical evidence."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

import msgspec
from medre.core.events.attachments import (
    ATTACHMENT_PAYLOAD_KEY,
    AttachmentDescriptor,
    AttachmentDescriptorError,
    attachment_descriptor_from_event_payload,
    declared_descriptor_from_event_payload,
)
from medre.core.events.canonical import CanonicalEvent, EventRelation, NativeRef
from medre.core.events.metadata import EventMetadata, NativeMetadata, TransportMetadata

from .config import ChatmailConfig, plain_text, sender_name


def native_id(profile: str, message_id: int) -> str:
    """Local message IDs belong to a persistent Chatmail profile namespace."""
    return f"{profile}:{message_id}"


def contact_address(value: object) -> str | None:
    """Accept a bounded native contact address without rewriting it.

    The address is recorded as observed platform identity, never used as a
    contact lookup key. Absent, malformed, padded or whitespace-bearing
    values are omitted rather than guessed.
    """
    if not isinstance(value, str) or not plain_text(value):
        return None
    if not value or value != value.strip() or any(char.isspace() for char in value):
        return None
    return value if len(value) <= 1024 else None


def native_seconds(value: object) -> int | None:
    """Accept a positive native unix-seconds timestamp; omit anything else."""
    return value if type(value) is int and value > 0 else None


#: Media view types the pinned 2.72.0 snapshots report for downloaded files,
#: mapped to the transport-neutral attachment kinds.
MEDIA_VIEW_TYPES: dict[str, str] = {
    "Image": "image",
    "Gif": "image",
    "Sticker": "image",
    "Audio": "audio",
    "Voice": "audio",
    "Video": "video",
    "File": "file",
}


def _is_media_placeholder(snapshot: Mapping[str, Any]) -> bool:
    """Native evidence that a ``Text`` snapshot announces an attachment.

    The pinned native core stores pre-messages for deferred attachment
    downloads with ``Viewtype::Text`` and ``DownloadState::Available``
    (receive_imf.rs), while the RPC shape still carries the announced
    file's real name and announced byte size through ``fileName`` and
    ``fileBytes`` (message.rs ``get_filename`` / ``get_filebytes``).
    Either file fact therefore distinguishes a media placeholder from a
    text item using supported native evidence alone; without one, Text is
    never treated as proof that the pending item is text.
    """
    name = snapshot.get("fileName")
    if isinstance(name, str) and name:
        return True
    size = snapshot.get("fileBytes")
    return type(size) is int and size > 0


def media_descriptor(
    snapshot: Mapping[str, Any], kind: str, *, unavailable: str | None = None
) -> AttachmentDescriptor | None:
    """Declared attachment facts from one media snapshot.

    Without *unavailable*, ``None`` marks a native shape that cannot yield
    usable content, such as a Done media message without its blob path or
    byte size. With *unavailable*, the declared facts alone resolve to that
    unavailable fact: a stalled native download never produced a blob, so
    no blob path or measured size is demanded.
    """
    path = snapshot.get("file")
    file_bytes = snapshot.get("fileBytes")
    if unavailable is None and (
        not isinstance(path, str)
        or not path
        or type(file_bytes) is not int
        or file_bytes < 0
    ):
        return None
    filename = snapshot.get("fileName")
    mime = snapshot.get("fileMime")
    width = snapshot.get("dimensionsWidth")
    height = snapshot.get("dimensionsHeight")
    duration = snapshot.get("duration")
    return AttachmentDescriptor(
        kind=kind,
        filename=filename if isinstance(filename, str) and filename else None,
        mime_type=mime if isinstance(mime, str) and mime else None,
        size_bytes=file_bytes if type(file_bytes) is int and file_bytes >= 0 else None,
        width=width if type(width) is int and width >= 0 else None,
        height=height if type(height) is int and height >= 0 else None,
        duration_ms=duration if type(duration) is int and duration >= 0 else None,
        unavailable_reason=unavailable,
    )


def attachment_unavailable(event: CanonicalEvent, reason: str) -> CanonicalEvent:
    """Resolve one decoded media event to an explicit unavailable fact."""
    try:
        descriptor = declared_descriptor_from_event_payload(event.payload)
    except AttachmentDescriptorError:
        descriptor = attachment_descriptor_from_event_payload(event.payload)
    if descriptor is None:
        raise ValueError("Chatmail media events always carry an attachment descriptor")
    payload = {
        **event.payload,
        ATTACHMENT_PAYLOAD_KEY: descriptor.with_unavailable(reason).to_payload(),
    }
    return msgspec.structs.replace(event, payload=payload)


MAX_QUOTED_EXCERPT_BYTES = 256


def quote_excerpt(value: object) -> str | None:
    """Retain a bounded, printable excerpt of a quoted message's text.

    The excerpt is a single line: whitespace runs collapse to single spaces
    and the result must stay printable and within the byte bound. Absent,
    empty, whitespace-only, control-bearing or oversized quote text yields
    ``None`` — a truncated or rewritten excerpt is never invented.
    """
    if not isinstance(value, str):
        return None
    excerpt = " ".join(value.split())
    if (
        not excerpt
        or not excerpt.isprintable()
        or len(excerpt.encode("utf-8")) > MAX_QUOTED_EXCERPT_BYTES
    ):
        return None
    return excerpt


def quote_displayname(quote: Mapping[str, Any]) -> str | None:
    """Effective display name of the quoted message's sender, when supplied.

    The pinned RPC 2.71 ``MessageQuote`` WithMessage shape supplies
    ``overrideSenderName`` (optional) and ``authorDisplayName``; an override
    is the effective presentation name and supersedes the author. Values
    that fail the bounded single-line display claim are omitted rather than
    guessed.
    """
    for key in ("overrideSenderName", "authorDisplayName"):
        if sender_name(quote.get(key)):
            return quote[key]
    return None


def chat_protected(info: Mapping[str, Any]) -> bool | None:
    """Return the observed native conversation-protection flag.

    Older RPC shapes supplied ``isEncrypted`` on ``BasicChat``. Core 2.70
    removed the ability to send or receive unencrypted messages and core 2.71
    dropped the reporting APIs, so RPC 2.71 shapes omit the field. Absence is
    not observed evidence and yields ``None`` rather than an inferred value;
    malformed values also yield ``None``.
    """
    protected = info.get("isEncrypted")
    return protected if type(protected) is bool else None


def chat_facts(info: Mapping[str, Any]) -> dict[str, Any]:
    """Validated native conversation facts observed at connection setup.

    The RPC ``BasicChat`` shape supplies ``name`` and ``chatType``; older
    shapes also supplied ``isEncrypted``, which core 2.71 removed with the
    unencrypted-messaging APIs. Only observed, validated values are recorded;
    absent or malformed protection evidence is omitted rather than inferred.
    """
    facts: dict[str, Any] = {}
    if info.get("chatType") in {"Group", "Single"}:
        facts["chat_type"] = info["chatType"]
    name = info.get("name")
    if (
        isinstance(name, str)
        and plain_text(name)
        and bool(name.strip())
        and name.isprintable()
        and len(name.encode("utf-8")) <= 1024
    ):
        facts["chat_name"] = name
    protected = chat_protected(info)
    if protected is not None:
        facts["chat_protected"] = protected
    return facts


class ChatmailCodec:
    def __init__(
        self,
        config: ChatmailConfig,
        profile: str,
        chat_facts: Mapping[int, Mapping[str, Any]] | None = None,
    ) -> None:
        self.config = config
        self.profile = profile
        self.chat_facts: Mapping[int, Mapping[str, Any]] = dict(chat_facts or {})

    def decode(
        self,
        snapshot: Mapping[str, Any],
        *,
        timestamp: datetime,
        exhausted_reason: str | None = None,
    ) -> CanonicalEvent | None:
        message_id = snapshot.get("id")
        conversation = snapshot.get("chatId")
        sender_id = snapshot.get("fromId")
        text = snapshot.get("text")
        sender = snapshot.get("sender")
        view_type = snapshot.get("viewType")
        kind = MEDIA_VIEW_TYPES.get(view_type) if type(view_type) is str else None
        download_state = snapshot.get("downloadState")
        if (
            kind is None
            and exhausted_reason is not None
            and download_state != "Done"
            and _is_media_placeholder(snapshot)
        ):
            # A Text snapshot with an incomplete download and native file
            # evidence is a pinned pre-message placeholder for an
            # attachment, so terminal admission must not advance past it
            # without the promised unavailable descriptor: the generic
            # file kind carries the announced declared facts.
            kind = "file"
        # A stalled download decodes only through the caller's explicit
        # terminal reason: the media facts stay declared-never-downloaded
        # and the descriptor records why the content is absent.
        exhausted = (
            exhausted_reason is not None
            and download_state != "Done"
            and kind is not None
        )
        if (
            type(message_id) is not int
            or message_id <= 9
            or type(conversation) is not int
            or conversation not in self.config.chats
            or type(sender_id) is not int
            or sender_id <= 9
            or snapshot.get("state") not in {10, 13, 16}
            or (download_state != "Done" and not exhausted)
            or (view_type != "Text" and kind is None)
            or snapshot.get("isInfo") is not False
            or snapshot.get("isEdited") is not False
            or not isinstance(sender, Mapping)
            or sender.get("isBlocked") is not False
            or not isinstance(text, str)
            or not plain_text(text)
            or (kind is None and not text.strip())
            or len(text.encode("utf-8")) > self.config.max_text_bytes
        ):
            return None
        channel = str(conversation)
        sent_timestamp = snapshot.get("timestamp")
        if type(sent_timestamp) is int and sent_timestamp > 0:
            try:
                timestamp = datetime.fromtimestamp(sent_timestamp, tz=timezone.utc)
            except (ValueError, OverflowError, OSError):
                return None
        reference = native_id(self.profile, message_id)
        identity = json.dumps([self.config.adapter_id, self.profile, message_id])
        relations: tuple[EventRelation, ...] = ()
        quote = snapshot.get("quote")
        if isinstance(quote, Mapping) and quote.get("kind") == "WithMessage":
            quoted_id, quoted_chat = quote.get("messageId"), quote.get("chatId")
            if type(quoted_id) is int and quoted_id > 9 and quoted_chat == conversation:
                attribution = quote_displayname(quote)
                relations = (
                    EventRelation(
                        relation_type="reply",
                        target_event_id=None,
                        target_native_ref=NativeRef(
                            self.config.adapter_id,
                            channel,
                            native_id(self.profile, quoted_id),
                        ),
                        key=None,
                        fallback_text=quote_excerpt(quote.get("text")),
                        metadata={"displayname": attribution} if attribution else {},
                    ),
                )
        label = sender.get("displayName")
        if not plain_text(label) or not label.strip() or not label.isprintable():
            label = f"contact {sender_id}"
        presentation = snapshot.get("overrideSenderName")
        claimed_sender = (
            {"sender_override": presentation} if sender_name(presentation) else {}
        )
        # Core 2.71 removed ``Message.show_padlock`` from the JSON-RPC shape
        # after forcing encryption on every message. Absence is no per-message
        # evidence, so it stays false rather than inferring protection for a
        # legacy pending message or claiming an unobserved native fact.
        encrypted_and_signed = snapshot.get("showPadlock") is True
        native: dict[str, Any] = {
            "schema_version": 1,
            "profile_id": self.profile,
            "account_id": self.config.account_id,
            "chat_id": conversation,
            "message_id": message_id,
            "contact_id": sender_id,
            "sender_label": label,
            **claimed_sender,
            "encrypted_and_signed": encrypted_and_signed,
        }
        address = contact_address(sender.get("address"))
        if address is not None:
            native["sender_address"] = address
        timestamp_sent = native_seconds(sent_timestamp)
        if timestamp_sent is not None:
            native["timestamp_sent"] = timestamp_sent
        timestamp_received = native_seconds(snapshot.get("receivedTimestamp"))
        if timestamp_received is not None:
            native["timestamp_received"] = timestamp_received
        conversation_facts = self.chat_facts.get(conversation)
        if conversation_facts:
            native.update(conversation_facts)
        # Explicitly opted-in public projection for core's transport-neutral
        # bridge context; arbitrary native data never crosses the boundary.
        native["public_facts"] = {"encrypted_and_signed": encrypted_and_signed}
        payload: dict[str, Any] = {"body": text}
        if kind is not None:
            declared = media_descriptor(
                snapshot, kind, unavailable=exhausted_reason if exhausted else None
            )
            if declared is None:
                # A Done media message without usable content facts is
                # recorded honestly instead of being silently skipped.
                payload[ATTACHMENT_PAYLOAD_KEY] = AttachmentDescriptor(
                    kind=kind, unavailable_reason="malformed_source"
                ).to_payload()
            else:
                # A stalled download resolves to the complete unavailable
                # form; a downloaded snapshot keeps the retention-pending
                # declared form.
                payload[ATTACHMENT_PAYLOAD_KEY] = (
                    declared.to_payload()
                    if exhausted
                    else declared.to_declared_payload()
                )
        return CanonicalEvent(
            event_id="chatmail:" + hashlib.sha256(identity.encode()).hexdigest(),
            event_kind="message.created" if kind is None else "message.file",
            schema_version=1,
            timestamp=timestamp,
            source_adapter=self.config.adapter_id,
            source_transport_id=f"{self.profile}:contact:{sender_id}",
            source_channel_id=channel,
            parent_event_id=None,
            lineage=(),
            relations=relations,
            payload=payload,
            source_native_ref=NativeRef(self.config.adapter_id, channel, reference),
            metadata=EventMetadata(
                transport=TransportMetadata(protocol="chatmail", substrate="ip"),
                native=NativeMetadata(data={"chatmail": native}),
            ),
        )
