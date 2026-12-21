# Chatmail adapter contract

## Boundary

The `chatmail` provider is a hybrid adapter. It delegates account storage,
SMTP/IMAP, encryption and wire retries to the official RPC client and server.
Registration, configuration, metadata projection, rendering and fake adapters
MUST remain importable without the SDK.

Runtime MUST use an explicitly selected configured account and an allowlist of
accepted ordinary chats. A profile MUST have one MEDRE owner. Configuration
loading and runtime preflight MUST NOT provision accounts or create directories.
`init` is the explicit provisioning boundary. Native client and server versions
MUST agree with the native core version returned by the running server.

## Identity and ingress

Chat IDs, contact IDs and message IDs are local to a native profile. Canonical
IDs and native references MUST include the profile identity, preventing local ID
reuse from binding evidence from different profiles. Email addresses MUST NOT be
used as contact identity lookup keys.

Supplied native facts are recorded, not discarded. Each admitted event's native
namespace carries the contact's email address as `sender_address` when the
snapshot supplies a usable one, the native send and receive times as
`timestamp_sent` and `timestamp_received` in unix seconds, and the validated
conversation facts (`chat_type`, `chat_name`, `chat_protected`) observed at
connection setup from the RPC's `BasicChat` shape. Core 2.70 removed the
ability to send or receive unencrypted messages and core 2.71 removed the
reporting APIs, so RPC 2.71 shapes carry neither `BasicChat.isEncrypted` nor
`Message.showPadlock`. Explicit protection values are trusted verbatim;
absent, malformed, or unrecognized conversation evidence is omitted rather
than inferred from the native protocol contract. Malformed, padded,
whitespace-bearing, nonpositive or oversized values MUST be omitted rather
than rewritten or guessed. Attribution
projects `sender_address` as
`source_sender_handle` (the platform's actual identity) and degrades to the
profile-scoped transport ID when no usable address exists. A bounded
`public_facts` projection — currently `encrypted_and_signed` only — is the
single opted-in source of chatmail facts for core's transport-neutral bridge
context; arbitrary native data MUST NOT cross that boundary.
`encrypted_and_signed` records explicit `showPadlock` evidence when the
snapshot supplies it and remains `false` when the field is absent, including
for RPC 2.71 shapes; it never promotes protocol-forced encryption or a legacy
pending message with missing per-message evidence into an observed claim. That
metadata is not proof of bridge confidentiality.

First-use checkpoints baseline existing chat history before native I/O starts.
On restart, messages beyond the durable cursor are admitted with recovered
provenance; subsequent arrivals use live provenance. Native timestamps are
preserved when present. Complete eligible text is admitted through the core's
durable admission seam before its cursor advances. A checkpoint failure MUST
leave the message retryable with the same canonical identity. A partial text
message MUST NOT advance its cursor; other chats may continue independently.
`Available` text triggers one native full-download request until its state changes.
`Failure` retries at most once per polling interval within a bounded attempt
budget; past the budget the item is terminal — a media message admits
descriptor-only with `content_missing` and a text item advances without a text
admission — so one natively stuck download cannot hold a conversation cursor
forever. `Undecipherable` remains terminal and advances without a text
admission. New native message IDs can replace an incomplete item after download.

SDK notifications are coalesced into a wakeup rather than retained in unbounded
Python account queues. Diagnostic-only event batches do not trigger a full
history scan; unknown event kinds still wake the scanner, and the interval poll
remains a fallback. Native storage remains the recovery source. A scan batch
handles at most 32 messages per chat before yielding to outbound processing.
The native API enumerates a chat's IDs without pagination; large chat histories
therefore have enumeration cost even though payload processing is bounded.

Controls, blocked contacts, self echoes, edits and media MUST NOT masquerade as fresh
text. Native reply references are restricted to the same profile and chat. Outbound text
replies MAY select a native `quotedMessageId` only from core's `bound` destination-
scoped target fact, never from a relation's unverified native reference. Ambiguous,
missing, or unavailable core bindings MUST use inline fallback. The adapter MUST check
the active profile UUID and native message's exact chat before submission. Unresolved,
untrusted, malformed, cross-profile, rebound, or unavailable targets MUST degrade to
readable inline reply text. Threads remain plain-text fallbacks. Encryption/signature
metadata describes native evidence and MUST NOT imply bridge confidentiality.

The selected native reference and fully attributed fallback MUST remain part of one
immutable journal attempt. Both native and fallback bodies MUST fit the rendering budget
before admission. The message-ID component of a native reference MUST be canonical ASCII
decimal within the RPC's ordinary unsigned 32-bit range. Unusable profile or message IDs
MUST select the retained fallback without a native lookup. A persisted submission fence
MUST precede either form of native send; an accepted native ID MUST survive restart and
feedback retries without rechecking the parent or submitting again. Nullable quote
columns MUST preserve pending native IDs when opening a journal created without quote
support.

## Outbound ownership

`deliver` accepts only renderer-ready payloads for an allowed chat. It MUST reject
before admission when immutable attempt provenance or the feedback sink is
absent, and MUST reject contradictory event/target provenance.

The private SQLite journal bounds queued attempts using `max_pending`. Admission
returns `deferred` with `local_queue` confirmation and no native message ID. The
worker persists a submission claim before invoking native send. A correlated
native message remains pending until the server reports state 26 or 28, each of
which permits a `remote_service` handoff fact for SMTP acceptance with
state-differentiated evidence: state 26 (`OutDelivered`) confirms acceptance
by the outgoing SMTP server only; recipient delivery and reading are unconfirmed.
State 28 (`OutMdnRcvd`) additionally carries a native MDN (read receipt) and
reports reading as confirmed by that MDN. State 24
produces permanent failure. These facts MUST NOT imply more than their native
state, bridge confidentiality, or relay acceptance.

Exact provenance remains associated with the native ID until core acknowledges
feedback. Feedback failure MUST NOT resubmit the native message. Recovery polls
correlated native jobs; it MUST abandon recovered unsent work and uncertain
submissions rather than dispatch a stale attempt or risk a duplicate send.
Native message identity and chat ownership MUST match before reporting handoff.
The journal is adapter evidence, not authority over core outbox or retry state.

## Lifecycle and capabilities

Native blocking operations execute outside the event loop with bounded waits.
Timeout and cancellation terminate the owned native process and drain its client
threads. Transient session failure reconnects through a fresh profile-owning
session. Partial reconnect setup is torn down on failure; cursor maps are
published only after every configured chat passes validation and native I/O
has started. A failed admission or checkpoint for one chat leaves that chat
retryable without preventing other chats from progressing or outgoing feedback
from being flushed. Shutdown stops ingress and retains pending native correlation.
Diagnostics MUST omit private paths, QR payloads and credentials.

Capabilities advertise text, attachments, direct and group conversations,
store-and-forward, and native replies for validated, same-profile/same-chat
text targets, with readable fallback for unavailable targets. Threads remain
fallback-only. Each instance exposes its configured text budget.
Native mutations, read receipt forwarding, typing notifications, presence,
puppeting and bridge-wide encryption are not advertised.

Media messages admit through the runtime attachment seam: blob bytes are read
under the transfer permits and policy deadline, size budgets refuse oversized
content, and bytes that cannot be supplied admit an explicit unavailable
descriptor instead of skipping the message. Outbound attachment claims render
only from retained descriptors, and delivery loads their bytes through the same
seam into the durable queue.

`metadata_fields` stays false: the adapter validates renderer payloads but has
no native channel that transmits structured metadata fields, and core's
bridge-context copy of `public_facts` is not a chatmail transport capability.
`identity_encryption` stays false: chatmail identities are native email
addresses managed by Delta Chat's key-contact model, which is not an
adapter-level identity-encryption capability MEDRE can report.

Failed partial downloads are retried at most once per polling interval inside
the bounded attempt budget; native `InProgress` work is not resubmitted.
Profile CLI commands honor environment overrides, escape terminal controls in
peer labels, and keep native exception details out of public output. No native
session remains open during QR input.

Recovered queued attempts MUST report that native submission never occurred;
only recovered submission claims have an uncertain native outcome. Neither is
resubmitted using an expired dispatch attempt. RPC request rejections during a
conversation scan leave the native session running and other chats progressing.
The polling interval paces retries after a rejected download, and those
attempts consume the same bounded budget.

Profile shutdown MUST release its lease even if draining native calls times out.
Shutdown kills the owned native process when its close drain misses the
configured timeout, drains the killed process and its client threads within a
fixed bound, and reaps the native process before the lease is released whenever
that drain completes. A pending native call surfaces a session error once the
process dies instead of blocking its caller or interpreter exit, and a
replacement session may start immediately after shutdown.

A startup worker owns SDK initialization and retirement until that boundary
completes. Shutdown MUST fence native process publication before releasing
its lease: a process published after retirement was requested is killed
before the SDK can wait indefinitely for its initial health reply. The
startup worker drains its captured client. Shutdown calls serialize. The
shutdown owner controls the graceful-close window for an initialized
client, including when an ordinary RPC fails or is cancelled. Drain
the client and close its pipes; retirement remains best effort if the SDK or
OS itself cannot complete the close. Stop during executable discovery MUST
prevent subsequent client construction after lease release. During any
residual native completion window, `accounts.lock` prevents two managers
from acquiring the same accounts database. A competing startup that loses
the lock surfaces a bounded retryable start failure.
Peer display labels MUST be printable on one line before relay attribution.

## Per-message native attribution

By default, `native_sender_attribution` adds the source sender and optional origin
label to Delta Chat's native `overrideSenderName` presentation field. It MUST NOT
change the sending account, contact profile, or email address. Source verification
annotations remain attached to the display label. The existing body prefix remains
independently controlled by `relay_prefix`; setting `native_sender_attribution: false`
disables the native presentation field.

Native names MUST fit 1024 UTF-8 bytes and contain no control characters,
bidirectional controls, invisible Unicode format characters (except U+200C and
U+200D joiners), or line separators. A valid label MUST also contain a visible base character;
joiners and combining marks alone cannot form a sender name. JSON Schema `maxLength` counts Unicode
characters, not encoded bytes; the sender-name validator enforces the byte cap
at ingress, rendering and delivery boundaries. Unsafe, absent or oversized
display names omit only this optional field;
the configured body remains intact. Delivery validation MUST reject malformed
renderer payloads rather than silently changing their claims.

The durable journal MUST bind native presentation to the same immutable attempt as
the body and destination. Migration of older rows adds an absent sender override
without changing native correlations or recovery policy. Incoming native overrides
are retained as bounded `sender_override` display claims, separately from the
profile-scoped contact identity and `sender_label`. They MUST NOT grant original
sender identity, encryption, relation binding, or delivery authority.

This carrier conveys native sender/origin presentation, not the complete shared
bridge-context object or canonical event references. SMTP acceptance still
yields only `remote_service` confirmation, with note evidence differentiated by
native state: outgoing-server accepted, recipient delivery and reading unconfirmed
(26), or MDN-confirmed reading (28);
neither implies relay acceptance or bridge confidentiality.

## Native health notifications

The provider MUST use the same retained native state for health probes and the
optional `AdapterContext.report_health` sink. Reports MUST describe settled
`healthy`, `degraded` or `failed` observations for the bound adapter. Startup and
stop MUST delimit the reporting lifetime; retired callbacks MUST NOT publish
for a replacement. Observer exceptions MUST NOT interrupt native operations,
release ownership, create receipts or authorize another send. Contexts without
the sink retain explicit-probe compatibility.

The existing selected-account connectivity observation MUST govern health:
a native connectivity value of at least 3000 is healthy; lower connectivity is
degraded. Native worker failure, recovery and permanent account/setup failures
MUST update retained health. Account connectivity does not replace SMTP,
recipient delivery or read evidence. No extra connectivity poller is introduced.

Account readiness MUST NOT be reported before a native connectivity observation.
Prepared startup MAY remain `starting` until the owner performs that observation;
abnormal owner failure MUST remain reportable without fabricating connectivity.

## Stopped-state declaration

The adapter MUST keep configuration-only `coverage` pure and SDK-free;
this preview MUST return `unsupported` rather than guessing an account
path. Under a retained existing MEDRE profile SQLite lease **and** native
`accounts.lock` flock, `resolve_coverage` MAY read a bounded, validated
`accounts.toml` and derive the configured `account_id` mapping through
`AccountConfig.dir`. The database MUST be `dc.db` inside that UUID
account directory, never `<account_id>/db.sqlite`.

Automatic `capture-config` selection MUST refuse missing/ambiguous IDs,
multiple accounts, malformed registry, traversal, symlinked/hard-linked files,
unsafe opaque input, unexpected native files, nonempty `dc.db-blobs`, or unsupported SQLite
state. It MUST select the exact registry, native database as SQLite backup
(including committed WAL), and `chatmail-pending.sqlite` journal containing
accepted/uncertain send fences. The native `accounts.lock` and MEDRE SQLite
lease are excluded from captured bytes: neither file grants ownership after
restore. The empty blob directory MAY be reconstructed by native startup.

Both locks MUST be retained from resolution through capture and publication,
with reverse-order cleanup on failure. Native account-manager exclusion uses
the released Delta Chat core's `fd_lock` semantics on supported Unix hosts;
no file is created/truncated merely to acquire a lock. A running pinned native account manager MUST block acquisition of its
accounts.lock. Non-cooperating processes and other hosts remain outside the
machine-local exclusion claim. The native lock is the machine-local exclusion
authority for a running native manager, while the MEDRE SQLite lease gates
MEDRE commands: a second MEDRE session is refused before any native process is
spawned. A native acquisition refused by a live manager surfaces as a retryable
session start failure after the manager's bounded backoff, and the lock is
released when the native process dies, so a killed native process cannot keep
the profile excluded or cause concurrent access while unreaped.
A blob-bearing or multi-account
profile requires a separately qualified coherent native export.

## Operator command namespace

The provider MUST contribute its profile commands under `medre adapter chatmail`
through MEDRE's isolated CLI registration and dispatch hooks. Generic help MUST
remain SDK-free and MUST NOT open a native profile. The standalone
`medre-chatmail` entry point MUST use the same parser definitions and execution
policy. Both paths MUST retain exit status, hidden secret input, profile locks,
native cleanup, and configuration/environment selection. Provisioning remains
an explicit operator action; runtime startup MUST NOT create an identity.

The commands stage provisioning observations: `init` configures the profile
from an explicit relay payload, `accounts` reports configured state, `join`
completes one native secure join and observes native send readiness for that
conversation, and `chats` enumerates ordinary conversations of the profile.
A configured profile is not relay service acceptance, and an accepted chat is
not recipient delivery evidence; relay-side limits and message outcomes remain
observable only through delivery feedback. Command results MUST NOT be
presented as relay acceptance, delivery, or read evidence, and they grant no
send authority; routing configuration governs bridge traffic.

## Common diagnostic projection

Native and SDK-free adapters MUST expose the core common diagnostic keys.
`health` MUST match the same retained observation returned by `health_check`;
`mode` MUST distinguish `live` from `fake`. Legacy provider-specific keys MUST
remain available. Unobserved connection state, uncounted delivery failures,
and unavailable reconnect/error details MUST remain `None`, rather than
fabricated success, zero counts or inferred remote reachability. Cumulative
`reconnects` MUST NOT be relabeled as consecutive `reconnect_attempts`.
