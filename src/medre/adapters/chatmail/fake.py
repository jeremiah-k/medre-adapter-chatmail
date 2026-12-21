"""SDK-free fake using the provider's codec and rendered-payload checks."""

from datetime import datetime, timezone
from uuid import uuid4

from medre.core.contracts.adapter import (
    AdapterContext,
    AdapterHandoffResult,
    AdapterInfo,
    AdapterSendError,
)
from medre.core.events.canonical import CanonicalEvent
from medre.core.rendering.renderer import RenderingResult
from medre.core.supervision.diagnostic_contract import COMMON_DIAGNOSTIC_KEYS

from .adapter import ChatmailAdapter, validate_payload
from .config import ChatmailConfig, chat_id
from .startup_info import build_startup_info

#: Maximum history size for the fake's delivery records, mirroring the
#: bounded tracking lists of the core fake adapters.
_FAKE_HISTORY_LIMIT = 1000


class FakeChatmailAdapter(ChatmailAdapter):
    def __init__(self, adapter_id: str, config: ChatmailConfig | None = None) -> None:
        super().__init__(config or ChatmailConfig(adapter_id, chats=(10,)))
        self.delivered_payloads: list[RenderingResult] = []
        self.delivered_attachments: list[tuple[str, str | None, int]] = []
        self._started = False

    async def start(self, ctx: AdapterContext) -> None:
        self.ctx = ctx
        self._mark_started(ctx)
        self._started = True

    async def stop(self, timeout: float = 5.0) -> None:
        self._started = False

    async def deliver(self, result: RenderingResult) -> AdapterHandoffResult:
        from dataclasses import replace

        config = self.config
        channel = chat_id(result.target_channel)
        if channel not in config.chats:
            config = replace(config, chats=(*config.chats, channel))
        descriptor = validate_payload(result, config)[-1]
        if not self._started:
            raise AdapterSendError("Chatmail fake is not started")
        if descriptor is not None:
            # The offline lane drives the same seam staging as the real
            # delivery leg: bytes load under one transfer permit and the
            # policy deadline, and the measured length is recorded against
            # the claimed descriptor facts. Content is never fabricated and
            # never retained: the fake keeps no durable journal, so the
            # journaled half of the real delivery leg stays native-owned.
            _kind, _filename, _mime, data = await self._stage_attachment(
                result, descriptor
            )
            self.delivered_attachments.append(
                (descriptor.kind, descriptor.filename, len(data))
            )
            del self.delivered_attachments[:-_FAKE_HISTORY_LIMIT]
        self.delivered_payloads.append(result)
        del self.delivered_payloads[:-_FAKE_HISTORY_LIMIT]
        return AdapterHandoffResult(
            native_message_id=f"fake-chatmail:{uuid4().hex}",
            native_channel_id=result.target_channel,
            note="SDK-free fake; no native delivery",
        )

    async def health_check(self) -> AdapterInfo:
        return AdapterInfo(
            self.adapter_id,
            self.platform,
            self.role,
            "0.4.0",
            self._capabilities,
            health="healthy" if self._started else "unknown",
        )

    def diagnostics(self) -> dict[str, object]:
        """Expose retained health and explicit unknowns without native I/O."""
        return {
            **dict.fromkeys(sorted(COMMON_DIAGNOSTIC_KEYS)),
            "health": "healthy" if self._started else "unknown",
            "mode": "fake",
            "fake": True,
            "started": self._started,
            "delivered": len(self.delivered_payloads),
        }

    def startup_info(self) -> dict[str, object]:
        """Startup facts mirroring the real adapter's pure-read provider.

        The fake never connects a native session, so no native profile
        identity is ever reported; only configured account facts appear.
        """
        return build_startup_info(self.config)

    def make_event(
        self,
        *,
        text: str,
        event_kind: str = "message.created",
        channel: str | None = None,
        attachment: tuple[str, str, int] | None = None,
    ) -> CanonicalEvent:
        """Decode one fake native snapshot through the provider's codec.

        ``attachment`` is one media message's declared ``(filename,
        mime_type, size_bytes)`` triple and requires the ``message.file``
        kind; the decoded descriptor stays retention-pending, so no content
        is fabricated. Without it the fake builds text events only.
        """
        from dataclasses import replace

        import msgspec

        from .codec import ChatmailCodec

        if attachment is None:
            if event_kind not in {"message.created", "message.text"}:
                raise ValueError("Chatmail fake source supports text messages")
        elif event_kind != "message.file":
            raise ValueError("an attachment claim requires the message.file kind")
        conversation = chat_id(channel or str(self.config.chats[0]))
        config = replace(
            self.config, chats=tuple(set(self.config.chats) | {conversation})
        )
        native = {
            "id": 10 + uuid4().int % 4_000_000_000,
            "chatId": conversation,
            "fromId": 10,
            "text": text,
            "state": 10,
            "downloadState": "Done",
            "viewType": "Text",
            "isInfo": False,
            "isEdited": False,
            "sender": {"isBlocked": False, "displayName": "Alice"},
        }
        if attachment is not None:
            filename, mime_type, size_bytes = attachment
            # A Done media snapshot: the codec reads declared facts only,
            # and resolving the fake blob path honestly reports the content
            # missing instead of inventing bytes.
            native.update(
                {
                    "viewType": "File",
                    "file": f"/native/fake-blobs/{filename}",
                    "fileName": filename,
                    "fileMime": mime_type,
                    "fileBytes": size_bytes,
                }
            )
        event = ChatmailCodec(config, "fake-profile").decode(
            native,
            timestamp=self.ctx.clock() if self.ctx else datetime.now(timezone.utc),
        )
        if event is None:
            raise ValueError("Invalid fake Chatmail message")
        return msgspec.structs.replace(event, event_kind=event_kind)
