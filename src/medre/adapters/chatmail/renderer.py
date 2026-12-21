"""Plain-text compatibility rendering using MEDRE attribution and fallbacks."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from medre.adapters.metadata import project_source_fields
from medre.core.events.attachments import (
    ATTACHMENT_PAYLOAD_KEY,
    attachment_descriptor_from_event_payload,
)
from medre.core.events.canonical import CanonicalEvent
from medre.core.events.text import select_message_body
from medre.core.rendering.attribution import (
    format_checked_relay_prefix,
    format_default_relay_prefix,
    resolve_relay_attribution,
)
from medre.core.rendering.relations import (
    compose_relation_text,
    destination_native_message_id,
)
from medre.core.rendering.renderer import RenderingContext, RenderingResult

from .config import ChatmailConfig, plain_text, sender_name


class ChatmailAttachmentUnavailableError(RuntimeError):
    """Fail-close signal: an unavailable attachment cannot be delivered.

    Raised when a ``message.file`` event carries no validated descriptor or
    one without retained content.  The message carries the stable reason
    code ``attachment_unavailable:<reason>`` (a core descriptor
    unavailable-reason code) so delivery evidence explains
    capability-versus-availability.  A text substitute is never sent.
    """


class ChatmailRenderer:
    name = "chatmail"

    def __init__(
        self,
        configs: Mapping[str, ChatmailConfig],
        source_attribution: Mapping[str, Any] | None = None,
    ) -> None:
        self.configs = dict(configs)
        self.source_attribution = dict(source_attribution or {})

    def can_render(self, event: CanonicalEvent, ctx: RenderingContext) -> bool:
        """Accept text events and any relation-bearing fallback request."""
        return (
            ctx.target_platform == "chatmail"
            and ctx.target_adapter in self.configs
            and ctx.delivery_strategy != "skip"
            and (
                event.event_kind in {"message.created", "message.text"}
                or (
                    event.event_kind == "message.file"
                    and ctx.delivery_strategy == "direct"
                )
                or (ctx.delivery_strategy == "fallback_text" and bool(event.relations))
            )
        )

    async def render(
        self, event: CanonicalEvent, ctx: RenderingContext
    ) -> RenderingResult:
        """Render attributed text, selecting a scoped native quote when bound.

        A reply relation with a destination-scoped bound fact contributes the
        native reference plus a budget-checked readable fallback; anything
        less keeps the reply inline in the message text.
        """
        if not self.can_render(event, ctx):
            raise ValueError("Unsupported Chatmail rendering target or strategy")
        config = self.configs[ctx.target_adapter]
        if (
            ctx.target_destination is not None
            and ctx.target_destination.kind != "channel"
        ):
            raise ValueError("Chatmail rendering requires a configured chat-ID channel")
        destination = config.destination(ctx.target_channel)
        text = select_message_body(event.payload)
        descriptor = None
        if event.event_kind == "message.file":
            descriptor = attachment_descriptor_from_event_payload(event.payload)
            if descriptor is None:
                # No descriptor payload at all (event never retained) fails
                # closed like an explicitly unavailable descriptor.
                raise ChatmailAttachmentUnavailableError(
                    "attachment_unavailable:not_retained"
                )
            if not descriptor.retained:
                # Unavailable content cannot be fabricated at the destination;
                # the stable reason code names why the content is missing.
                raise ChatmailAttachmentUnavailableError(
                    f"attachment_unavailable:{descriptor.unavailable_reason}"
                )
        fallback = ctx.delivery_strategy == "fallback_text"
        replies = [rel for rel in event.relations if rel.relation_type == "reply"]
        reply_id = None
        if not fallback and len(replies) == 1 and replies[0].target_event_id:
            candidate = destination_native_message_id(
                replies[0], ctx.target_adapter, ctx.target_channel, require_fact=True
            )
            if candidate is not None and plain_text(candidate):
                reply_id = candidate
        text = compose_relation_text(
            event, text, represented=(replies[0],) if reply_id is not None else ()
        )
        if not text.strip() and descriptor is None:
            raise ValueError("Chatmail message body must not be empty")
        attr_config = self.source_attribution.get(event.source_adapter)
        native = dict(event.metadata.native.data) if event.metadata.native else {}
        projected = project_source_fields(
            native,
            source_adapter=event.source_adapter,
            source_transport_id=event.source_transport_id,
            platform_hint=getattr(attr_config, "platform", None),
        )
        attr = resolve_relay_attribution(
            event,
            source_origin_label=ctx.source_origin_label,
            configured_origin_label=getattr(attr_config, "origin_label", None),
            source_attribution=ctx.source_attribution,
            projected_fields=projected,
        )
        prefix_template = config.relay_prefix
        if prefix_template is None:
            prefix = format_default_relay_prefix(attr, target_platform="chatmail")
        else:
            prefix = format_checked_relay_prefix(prefix_template, attr)
        if prefix.formatting_error:
            raise ValueError("Invalid Chatmail relay prefix template")
        text = prefix.rendered_prefix + text
        if not plain_text(text) or (not text.strip() and descriptor is None):
            raise ValueError("Chatmail message requires non-empty text")
        # Fail rather than silently cut an identity prefix or message content.
        limits = [config.max_text_bytes]
        if ctx.max_text_bytes is not None:
            limits.append(ctx.max_text_bytes)
        if len(text.encode("utf-8")) > min(limits) or (
            ctx.max_text_chars is not None and len(text) > ctx.max_text_chars
        ):
            raise ValueError("Rendered Chatmail text exceeds the destination budget")
        payload: dict[str, Any] = {"text": text, "chat_id": destination}
        if descriptor is not None:
            payload[ATTACHMENT_PAYLOAD_KEY] = descriptor.to_payload()
        # Core binds stored references to this exact destination. A relation's
        # own native ref cannot override an ambiguous or unavailable binding.
        # The active profile and native chat are checked again before sending.
        reply_fallback_applied = False
        if replies and not fallback:
            fallback_body = prefix.rendered_prefix + compose_relation_text(
                event, select_message_body(event.payload)
            )
            # Both outcomes must fit before durable admission. Never truncate
            # the attribution or reply prefix when a target disappears later.
            if (
                not plain_text(fallback_body)
                or len(fallback_body.encode("utf-8")) > min(limits)
                or (
                    ctx.max_text_chars is not None
                    and len(fallback_body) > ctx.max_text_chars
                )
            ):
                raise ValueError(
                    "Chatmail reply fallback exceeds the destination budget"
                )
            if reply_id is not None:
                payload["reply_native_ref"] = reply_id
                payload["reply_fallback_text"] = fallback_body
            else:
                payload["text"] = fallback_body
                reply_fallback_applied = True
        if config.native_sender_attribution and attr.source_sender_label:
            # Keep verification annotations already attached by the source
            # projector. Never substitute an opaque transport ID for a name.
            name = attr.source_sender_label
            if attr.source_origin_label:
                name += f" [{attr.source_origin_label}]"
            if sender_name(name):
                payload["override_sender_name"] = name
        return RenderingResult(
            event_id=event.event_id,
            target_adapter=ctx.target_adapter,
            target_channel=ctx.target_channel,
            payload=payload,
            metadata={
                "chatmail": {"format": "plain", "attribution": "relay"},
                **(
                    {
                        "relay_prefix_template": prefix.template_used,
                        "relay_prefix_rendered": prefix.rendered_prefix,
                        "relay_prefix_variables_used": prefix.variables_used,
                        "relay_prefix_missing_variables": prefix.missing_variables,
                        "relay_prefix_unknown_variables": prefix.unknown_variables,
                        "relay_prefix_formatting_error": prefix.formatting_error,
                    }
                    if prefix.template_used
                    else {}
                ),
            },
            fallback_applied=(
                "strategy_fallback_text"
                if fallback
                else "relation_reply" if reply_fallback_applied else None
            ),
        )


def build_renderer(
    *,
    runtime_configs: Mapping[str, Any],
    all_runtime_configs: Mapping[str, Any],
    source_attribution: Mapping[str, Any],
) -> ChatmailRenderer | None:
    del all_runtime_configs
    configs = {
        rtc.adapter_id: rtc.config
        for rtc in runtime_configs.values()
        if rtc.enabled and rtc.config is not None
    }
    return ChatmailRenderer(configs, source_attribution) if configs else None
