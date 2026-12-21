"""Shared seam stubs for the Chatmail attachment tests."""

import hashlib

from medre.core.ingress import (
    AttachmentContentUnavailableError,
    AttachmentPolicyState,
    AttachmentRuntimeSeam,
    AttachmentTransferPermits,
    StoredAttachmentContent,
)

PHOTO_BYTES = b"\x89PNG-noise"
FILE_REF = "sha256:" + "b" * 64


class StubContent:
    """Association-scoped retained-content access backed by a dict."""

    def __init__(self, blobs=()):
        self.blobs = dict(blobs)
        self.calls = []

    async def load_for_event(self, event_id, content_ref):
        self.calls.append((event_id, content_ref))
        data = self.blobs.get((event_id, content_ref))
        if data is None:
            raise AttachmentContentUnavailableError(
                "no retained attachment", reason="content_missing"
            )
        return StoredAttachmentContent(content_ref, len(data), data)


class RetainedContent(StubContent):
    """Association-scoped retained content that mints core content refs.

    The live two-profile harness has no core storage between admission and
    rendering, so it retains admitted bytes itself the way core admission
    would: content-addressed SHA-256 references, association-scoped loads.
    """

    def retain(self, event_id: str, data: bytes) -> str:
        content_ref = "sha256:" + hashlib.sha256(data).hexdigest()
        self.blobs[(event_id, content_ref)] = data
        return content_ref


def make_seam(
    *,
    enabled=True,
    max_attachment_bytes=1024,
    timeout=5.0,
    content=None,
    max_concurrent=1,
    acquire_timeout=0.05,
):
    policy = AttachmentPolicyState(
        enabled=enabled,
        max_attachment_bytes=max_attachment_bytes,
        transfer_timeout_seconds=timeout,
    )
    return AttachmentRuntimeSeam(
        policy=policy,
        permits=AttachmentTransferPermits(
            max_concurrent=max_concurrent, acquire_timeout_seconds=acquire_timeout
        ),
        content=content if content is not None else StubContent(),
    )
