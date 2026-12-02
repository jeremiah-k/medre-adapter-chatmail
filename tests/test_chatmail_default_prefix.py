"""Default visible attribution tags the origin and names the full sender."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
from medre.core.events import CanonicalEvent, EventMetadata, NativeMetadata
from medre.core.rendering.renderer import RenderingContext

from medre.adapters.chatmail.config import ChatmailConfig
from medre.adapters.chatmail.renderer import ChatmailRenderer

CHAT = "10"


def message(native: dict[str, object] | None = None) -> CanonicalEvent:
    metadata = (
        EventMetadata(native=NativeMetadata(data=native)) if native else EventMetadata()
    )
    return CanonicalEvent(
        event_id="default-prefix-proof",
        event_kind="message.created",
        schema_version=1,
        timestamp=datetime.now(timezone.utc),
        source_adapter="source",
        source_transport_id="@sam:example.org",
        source_channel_id="!room:example.org",
        parent_event_id=None,
        lineage=(),
        relations=(),
        payload={"text": "Testing from medre"},
        metadata=metadata,
    )


def project(**fields: Any):
    def _project(*a: Any, **kw: Any) -> dict[str, str | None]:
        return {"source_sender_label": "River", **fields}

    return _project


@pytest.fixture
def renderer(monkeypatch):
    monkeypatch.setattr(
        "medre.adapters.chatmail.renderer.project_source_fields",
        project(source_platform="matrix"),
    )
    return ChatmailRenderer({"mail": ChatmailConfig("mail", chats=(int(CHAT),))})


def render_context(**overrides):
    return RenderingContext(
        target_adapter="mail",
        target_platform="chatmail",
        target_channel=CHAT,
        delivery_strategy="direct",
        **overrides,
    )


async def test_matrix_source_renders_origin_code_with_label(renderer):
    result = await renderer.render(
        message(), render_context(source_origin_label="MatrixRoom")
    )
    assert result.payload["text"] == "[MA] River/MatrixRoom: Testing from medre"
    assert result.metadata["relay_prefix_template"] == "[MA] {sender}/{origin_label}: "


async def test_matrix_source_without_label_omits_the_label_segment(renderer):
    result = await renderer.render(message(), render_context())
    assert result.payload["text"] == "[MA] River: Testing from medre"
    assert result.metadata["relay_prefix_template"] == "[MA] {sender}: "


async def test_simplexchat_source_renders_the_sc_origin_tag(renderer, monkeypatch):
    monkeypatch.setattr(
        "medre.adapters.chatmail.renderer.project_source_fields",
        project(source_platform="simplexchat"),
    )
    result = await renderer.render(
        message(), render_context(source_origin_label="SimpleX Group")
    )
    assert result.payload["text"] == "[SC] River/SimpleX Group: Testing from medre"


async def test_same_transport_source_renders_untagged(renderer, monkeypatch):
    monkeypatch.setattr(
        "medre.adapters.chatmail.renderer.project_source_fields",
        project(source_platform="chatmail"),
    )
    result = await renderer.render(
        message(), render_context(source_origin_label="AptMesh")
    )
    assert result.payload["text"] == "River: Testing from medre"


async def test_unknown_origin_renders_the_bare_sender(renderer, monkeypatch):
    monkeypatch.setattr(
        "medre.adapters.chatmail.renderer.project_source_fields",
        project(source_platform=None),
    )
    result = await renderer.render(
        message(), render_context(source_origin_label="AptMesh")
    )
    assert result.payload["text"] == "River: Testing from medre"


async def test_empty_prefix_disables_attribution(renderer):
    from dataclasses import replace

    config = replace(renderer.configs["mail"], relay_prefix="")
    result = await ChatmailRenderer({"mail": config}).render(
        message(), render_context(source_origin_label="MatrixRoom")
    )
    assert result.payload["text"] == "Testing from medre"
    assert not any(key.startswith("relay_prefix_") for key in result.metadata)


async def test_unusable_sender_leaves_no_prefix_metadata(renderer, monkeypatch):
    from medre.core.rendering.attribution import RelayAttribution

    monkeypatch.setattr(
        "medre.adapters.chatmail.renderer.resolve_relay_attribution",
        lambda *args, **kwargs: RelayAttribution(
            source_platform="matrix",
            source_sender_label="\x07",
            source_sender_short_label="   ",
        ),
    )
    result = await renderer.render(message(), render_context())
    assert result.payload["text"] == "Testing from medre"
    assert not any(key.startswith("relay_prefix_") for key in result.metadata)
