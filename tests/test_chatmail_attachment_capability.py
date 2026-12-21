"""Declared Chatmail attachment capability, real and fake."""

from conftest import rendered
from medre.core.events.attachments import ATTACHMENT_PAYLOAD_KEY

from medre.adapters.chatmail.adapter import CAPABILITIES
from medre.adapters.chatmail.fake import FakeChatmailAdapter

FILE_REF = "sha256:" + "c" * 64


def rendered_file_result():
    return rendered(
        payload={
            "text": "A photo",
            "chat_id": 10,
            ATTACHMENT_PAYLOAD_KEY: {
                "kind": "image",
                "filename": "photo.jpg",
                "mime_type": "image/jpeg",
                "size_bytes": 3,
                "content_ref": FILE_REF,
            },
        },
    )


def test_attachments_capability_is_declared():
    assert CAPABILITIES.attachments is True


async def test_fake_adapter_declares_and_validates_attachments(config, context):
    ctx, _ = context
    fake = FakeChatmailAdapter("mail", config)
    await fake.start(ctx)
    try:
        info = await fake.health_check()
        assert info.capabilities.attachments is True
        await fake.deliver(rendered_file_result())
        assert fake.delivered_payloads
    finally:
        await fake.stop()
