"""Typed shapes for common API payloads, realtime events and ACKs.

The server can add fields at any time, so the dicts are ``total=False``:
every listed key is optional and extra keys are still valid at runtime.
Use these types for autocomplete and static checks without changing the
runtime behaviour of the clients (which keep returning plain dicts).
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, TypedDict, Union

__all__ = [
    "JsonDict",
    "UserDict",
    "RoomDict",
    "RoomMemberDict",
    "MessageDict",
    "TrackDict",
    "VaslDict",
    "PlaylistDict",
    "CommentDict",
    "SessionDict",
    "ReplyRefDict",
    "AttachmentDict",
    "ReactionDict",
    "FileDict",
    "FileAudioMetadataDict",
    "UploadPresignInnerDict",
    "UploadPresignDataDict",
    "UploadPresignDict",
    "UploadFinalizeDict",
    "UploadBatchDict",
    "UploadResultDict",
    "UploadQuotaDict",
    "AuthSessionDict",
    "AuthLoginDict",
    "NotificationDict",
    "UnseenCountDict",
    "AckDict",
    "SendMessageAckDict",
    "MessagesInitAckDict",
    "VcJoinAckDict",
    "VoiceParticipantDict",
    "DevLimitsDict",
    "DevHealthDict",
    "DevMeDict",
    "RoomEnvelopeDict",
    "RoomStateDict",
    "RoomInitDict",
    "GamePlayerDict",
    "GameDict",
    "GameActionDict",
    "PollOptionDict",
    "PollDict",
    "PollVoteDict",
    "PollStatesDict",
    "StickerDict",
    "StickerListDict",
    "GifDict",
    "GifListDict",
    "ChatTabOrderDict",
    "ChatFolderDict",
    "ChatFoldersDict",
    "PinnedVaslsDict",
    "ListeningStateDict",
    "MusicSearchExtendedDict",
    "MessageEventDict",
    "TypingEventDict",
    "RoomModerationEventDict",
    "VoiceSignalDataDict",
    "IceCandidateDict",
    "VoiceEventDict",
    "RealtimeEventName",
    "RealtimeEventMap",
    "RealtimeEvent",
]

#: ISO-8601 timestamp string returned by the API.
Timestamp = str
#: Generic JSON object response for endpoints without a dedicated shape.
JsonDict = Dict[str, Any]


class UserDict(TypedDict, total=False):
    """User record (profile, search result, room member).

    ``id`` is the plain user id; ``_id`` appears on sub-documents. ``displayName``
    is the public handle, ``bio``/``telegram`` and ``profileEmoji`` are editable
    profile fields.
    """

    id: str
    _id: str
    userId: str
    displayName: str
    username: str
    bio: str
    telegram: str
    avatar: str
    profileEmoji: str
    role: str
    level: int
    isBot: bool
    isFrozen: bool
    followersCount: int
    followingCount: int
    createdAt: Timestamp


class RoomDict(TypedDict, total=False):
    """Chat room or channel record from ``/chat/rooms`` endpoints."""

    id: str
    _id: str
    roomId: str
    name: str
    title: str
    description: str
    slug: str
    roomType: str
    type: str
    isPublic: bool
    isChannel: bool
    ownerId: str
    memberCount: int
    membersCount: int
    avatar: str
    banner: str
    myRole: str
    permissions: str
    lastMessage: Optional["MessageDict"]
    unreadCount: int
    isPrivate: bool
    memberLimit: int
    currentUsers: int
    customId: Optional[str]
    settings: JsonDict
    myPermissions: str
    members: List["RoomMemberDict"]
    createdAt: Timestamp


class TrackDict(TypedDict, total=False):
    """Music track / song record returned by music and search endpoints."""

    id: str
    _id: str
    trackId: str
    songId: str
    title: str
    name: str
    artist: str
    artists: List[str]
    album: str
    genre: str
    duration: float
    durationSec: int
    url: str
    cover: str
    liked: bool
    plays: int
    playCount: int
    likes: int
    ownerId: str
    uploader: UserDict
    file: "FileDict"
    audioMetadata: "FileAudioMetadataDict"
    createdAt: Timestamp


class VaslDict(TypedDict, total=False):
    """Post (vasl) record returned by feed, search and profile endpoints."""

    id: str
    _id: str
    title: str
    description: str
    content: str
    type: str
    media: JsonDict
    file: "FileDict"
    files: List["FileDict"]
    author: UserDict
    user: UserDict
    userId: str
    ownerId: str
    liked: bool
    likes: int
    upvotes: int
    downvotes: int
    views: int
    commentsCount: int
    pinned: bool
    createdAt: Timestamp
    updatedAt: Timestamp


class PlaylistDict(TypedDict, total=False):
    """Music playlist record."""

    id: str
    _id: str
    name: str
    title: str
    description: str
    cover: str
    trackCount: int
    tracks: List[TrackDict]
    ownerId: str
    owner: UserDict
    isPublic: bool
    createdAt: Timestamp
    updatedAt: Timestamp


class CommentDict(TypedDict, total=False):
    """Comment on a post/file or story."""

    id: str
    _id: str
    content: str
    text: str
    userId: str
    user: UserDict
    author: UserDict
    fileId: str
    parentId: str
    likes: int
    liked: bool
    repliesCount: int
    createdAt: Timestamp
    updatedAt: Timestamp


class SessionDict(TypedDict, total=False):
    """Active login session returned by ``GET /auth/sessions``."""

    id: str
    _id: str
    sid: str
    sessionId: str
    userId: str
    user: UserDict
    current: bool
    ip: str
    userAgent: str
    createdAt: Timestamp
    expiresAt: Timestamp
    lastSeenAt: Timestamp


class RoomMemberDict(TypedDict, total=False):
    """Room member entry (``members`` endpoints and member lists)."""

    userId: str
    _id: str
    id: str
    user: UserDict
    displayName: str
    avatar: str
    role: str
    permissions: str
    restrictions: List[str]
    muted: bool
    mutedUntil: Timestamp
    banned: bool
    joinedAt: Timestamp
    display_name: str


class ReplyRefDict(TypedDict, total=False):
    """Referenced message inside ``replyTo`` (expanded or id-only)."""

    messageId: str
    _id: str
    id: str
    roomId: str
    content: str
    messageType: str
    sender: UserDict
    file: "FileDict"
    createdAt: Timestamp


class AttachmentDict(TypedDict, total=False):
    """One attachment or embedded media item on a message."""

    type: str
    url: str
    name: str
    filename: str
    mimeType: str
    size: int
    file: "FileDict"


class ReactionDict(TypedDict, total=False):
    """One reaction on a message."""

    emoji: str
    userId: str
    user: UserDict
    createdAt: Timestamp
    count: int


class FileAudioMetadataDict(TypedDict, total=False):
    """Audio tag block returned inside :class:`FileDict`."""

    title: str
    artist: str
    album: str
    duration: float
    cover: str
    year: int


class FileDict(TypedDict, total=False):
    """Uploaded file record (music, image, video, document, voice note)."""

    id: str
    _id: str
    fileId: str
    name: str
    filename: str
    url: str
    path: str
    mimeType: str
    size: int
    fileSize: int
    duration: float
    publicUrl: str
    storageKey: str
    audioMetadata: FileAudioMetadataDict
    ownerId: str
    createdAt: Timestamp


class MessageDict(TypedDict, total=False):
    """Chat message as returned by REST endpoints and ``new-message``."""

    id: str
    _id: str
    roomId: str
    room: str
    userId: str
    senderId: str
    clientMessageId: str
    tempId: str
    content: str
    messageType: str
    sender: UserDict
    replyTo: Union[ReplyRefDict, str]
    reply_to: JsonDict
    file: FileDict
    vaslId: str
    vaslShare: JsonDict
    vasl_share: JsonDict
    attachments: List[AttachmentDict]
    reactions: List[ReactionDict]
    poll: Optional["PollDict"]
    game: Optional["GameDict"]
    chosen: List[int]
    disabledByBan: bool
    location: JsonDict
    isEdited: bool
    isDeleted: bool
    deleted: bool
    pinned: bool
    seenCount: int
    createdAt: Timestamp
    updatedAt: Timestamp


class UploadPresignInnerDict(TypedDict, total=False):
    """Upload target details nested under ``upload`` or ``data.upload``."""

    url: str
    uploadUrl: str
    upload_url: str
    key: str
    objectKey: str
    object_key: str
    publicUrl: str
    public_url: str
    fields: Dict[str, str]
    headers: Dict[str, str]
    expiresAt: Timestamp
    expiresIn: int


class UploadPresignDataDict(TypedDict, total=False):
    """``data`` envelope of a presign response."""

    upload: UploadPresignInnerDict
    storage_key: str
    storageKey: str
    key: str
    fileId: str
    id: str
    _id: str
    url: str
    publicUrl: str
    public_url: str


class UploadPresignDict(TypedDict, total=False):
    """Presign response fields (both camelCase and snake_case surfaces)."""

    uploadUrl: str
    upload_url: str
    url: str
    key: str
    objectKey: str
    storage_key: str
    storageKey: str
    publicUrl: str
    public_url: str
    upload: UploadPresignInnerDict
    data: UploadPresignDataDict


class UploadFinalizeDict(TypedDict, total=False):
    """Finalize response: the stored file record or an id envelope."""

    ok: bool
    fileId: str
    id: str
    _id: str
    key: str
    url: str
    publicUrl: str
    public_url: str
    file: FileDict
    data: JsonDict


class UploadBatchDict(TypedDict, total=False):
    """``POST /uploads/batch`` response; each item carries its own outcome."""

    ok: bool
    results: List[JsonDict]
    files: List[UploadPresignDict]
    errors: List[JsonDict]
    data: JsonDict


class UploadResultDict(TypedDict, total=False):
    """Serialised :class:`vasl.models.UploadResult`."""

    file_id: Optional[str]
    public_url: Optional[str]
    key: Optional[str]
    content_type: str
    size: int


class UploadQuotaDict(TypedDict, total=False):
    """``GET /uploads/quota`` and upload-limit responses."""

    ok: bool
    limit: int
    used: int
    remaining: int
    maxFileSize: int
    max_file_size: int
    resetAt: Timestamp
    reset_at: Timestamp
    allowedTypes: List[str]
    data: JsonDict


class AuthSessionDict(TypedDict, total=False):
    """``GET /auth/session`` response."""

    ok: bool
    valid: bool
    userId: str
    sid: str
    user: UserDict
    data: JsonDict


class AuthLoginDict(TypedDict, total=False):
    """``POST /auth/login`` response; ``token`` may sit inside ``data``."""

    ok: bool
    token: str
    accessToken: str
    refreshToken: str
    userId: str
    user: UserDict
    data: JsonDict


class NotificationDict(TypedDict, total=False):
    """Notification entry."""

    id: str
    _id: str
    type: str
    title: str
    body: str
    read: bool
    seen: bool
    actor: UserDict
    createdAt: Timestamp


class UnseenCountDict(TypedDict, total=False):
    """``notifications.unseen_count()`` response."""

    count: int
    unseen: int
    unseenCount: int


class AckDict(TypedDict, total=False):
    """Generic success/failure ACK returned by socket calls and writes."""

    ok: bool
    success: bool
    status: str
    message: str
    error: str
    reason: str
    code: str


SendMessageAckDict = TypedDict(
    "SendMessageAckDict",
    {
        "ok": bool,
        "success": bool,
        "status": str,
        "message": Union[MessageDict, str],
        "error": str,
        "reason": str,
        "code": str,
        "messageId": str,
        "id": str,
        "_id": str,
        "tempId": str,
        "clientMessageId": str,
        "data": Union[MessageDict, JsonDict],
        "result": JsonDict,
    },
    total=False,
)


class MessagesInitAckDict(AckDict, total=False):
    """ACK of ``chat:room:messages-init`` (subscription + recent messages)."""

    roomId: str
    room: RoomDict
    messages: List[MessageDict]
    hasMore: bool
    nextCursor: Optional[str]
    total: int


class VoiceParticipantDict(TypedDict, total=False):
    """Voice-call participant entry returned by ``vc:join`` and ``vc:*`` events."""

    id: str
    _id: str
    userId: str
    displayName: str
    avatar: str
    role: str
    muted: bool
    micMuted: bool
    selfMuted: bool
    deafened: bool
    cameraOn: bool
    screenSharing: bool
    joinedAt: Timestamp
    socketId: str
    user: UserDict


# ``self`` is a keyword, so the exact wire key is declared with the
# functional TypedDict syntax; read it with ``ack.get("self")``.
VcJoinAckDict = TypedDict(
    "VcJoinAckDict",
    {
        "ok": bool,
        "success": bool,
        "error": str,
        "reason": str,
        "self": VoiceParticipantDict,
        "existingParticipants": List[VoiceParticipantDict],
        "participants": List[VoiceParticipantDict],
        "roomId": str,
        "iceServers": List[JsonDict],
    },
    total=False,
)


class DevLimitsDict(TypedDict, total=False):
    """``DevClient.limits()`` response."""

    ok: bool
    level: int
    limit: int
    used: int
    remaining: int
    window: str
    resetAt: Timestamp
    requestsPerMinute: int
    data: JsonDict


class DevHealthDict(TypedDict, total=False):
    """``DevClient.health()`` response."""

    ok: bool
    status: str
    healthy: bool
    version: str
    time: Timestamp
    uptime: float
    data: JsonDict


class DevMeDict(TypedDict, total=False):
    """``DevClient.me()`` / API-key metadata response."""

    ok: bool
    id: str
    _id: str
    name: str
    level: int
    scopes: List[str]
    quota: JsonDict
    rateLimit: JsonDict
    data: JsonDict


class RoomEnvelopeDict(AckDict, total=False):
    """Room write response carrying the created/joined room."""

    room: RoomDict
    roomId: str
    joined: bool


class RoomStateDict(RoomDict, total=False):
    """``room_state`` live room snapshot."""

    roomId: str
    room: RoomDict
    state: JsonDict
    settings: JsonDict
    participants: List[VoiceParticipantDict]
    memberCount: int
    onlineCount: int


class RoomInitDict(RoomDict, total=False):
    """``room_init`` response: room, recent messages and paging cursor."""

    roomId: str
    room: RoomDict
    messages: List[MessageDict]
    hasMore: bool
    nextCursor: Optional[str]
    total: int


class GamePlayerDict(TypedDict, total=False):
    """One player in a chat game invitation or match."""

    userId: str
    displayName: str
    avatar: str


class GameDict(TypedDict, total=False):
    """Game state embedded in a game message (chess, xo, connect4, ...)."""

    gameType: str
    status: str
    challenger: GamePlayerDict
    opponent: Optional[GamePlayerDict]
    turnUserId: str
    winnerUserId: str
    draw: bool
    seq: int
    state: JsonDict
    moves: List[JsonDict]
    timeControl: JsonDict


class GameActionDict(AckDict, total=False):
    """Invite/accept/move/resign/game response."""

    messageId: str
    roomId: str
    game: GameDict
    data: JsonDict


class PollOptionDict(TypedDict, total=False):
    """One poll option with its vote count."""

    text: str
    voters: int


class PollDict(TypedDict, total=False):
    """Poll block of a ``messageType == "poll"`` message."""

    question: str
    options: List[PollOptionDict]
    totalVoters: int
    multiple: bool
    anonymous: bool
    quiz: bool
    closed: bool
    seq: int
    closedAt: Timestamp


class PollVoteDict(AckDict, total=False):
    """Vote, retract or close poll response."""

    messageId: str
    roomId: str
    poll: PollDict
    chosen: List[int]


class PollStatesDict(AckDict, total=False):
    """``poll_states`` response keyed by message id."""

    polls: Dict[str, PollDict]


class StickerDict(TypedDict, total=False):
    """Saved or searched sticker item."""

    id: str
    _id: str
    url: str
    stickerUrl: str
    name: str
    emoji: str
    packSlug: str
    itemId: str
    width: int
    height: int
    sortOrder: int


class StickerListDict(TypedDict, total=False):
    """Paginated sticker list response."""

    stickers: List[StickerDict]
    total: int
    page: int
    limit: int
    hasMore: bool
    frequent: List[StickerDict]


class GifDict(TypedDict, total=False):
    """GIF provider or saved GIF item."""

    id: str
    _id: str
    url: str
    title: str
    previewUrl: str
    width: int
    height: int


class GifListDict(TypedDict, total=False):
    """GIF search/list response."""

    gifs: List[GifDict]
    results: List[GifDict]
    total: int
    page: int
    limit: int
    hasMore: bool
    nextCursor: Optional[str]


class ChatTabOrderDict(TypedDict, total=False):
    """Saved chat tab order."""

    chatTabOrder: List[str]


class ChatFolderDict(TypedDict, total=False):
    """One chat folder."""

    id: str
    _id: str
    name: str
    roomIds: List[str]
    sortOrder: int


class ChatFoldersDict(TypedDict, total=False):
    """Chat folders plus tab/folder order."""

    folders: List[ChatFolderDict]
    order: List[str]
    chatFolderOrder: List[str]
    chatTabOrder: List[str]


class PinnedVaslsDict(TypedDict, total=False):
    """Pinned posts response."""

    pinnedVaslIds: List[str]
    max: int


class ListeningStateDict(TypedDict, total=False):
    """Live listening state returned by ``listen_along``."""

    queue: List[JsonDict]
    currentIndex: int
    currentTime: float
    isPlaying: bool
    live: bool
    at: float
    serverNow: int


class MusicSearchExtendedDict(TypedDict, total=False):
    """Extended music search response with tracks and metadata."""

    songs: List[TrackDict]
    tracks: List[TrackDict]
    artists: List[JsonDict]
    playlists: List[PlaylistDict]
    total: int
    hasMore: bool
    query: str


class MessageEventDict(MessageDict, total=False):
    """Payload delivered to ``new-message`` realtime handlers.

    Same shape as :class:`MessageDict`; the event name is the distinction.
    """


class TypingEventDict(TypedDict, total=False):
    """Typing payloads (``typing``, ``peer-typing``, ``typing-start/stop``)."""

    roomId: str
    room: str
    userId: str
    senderId: str
    displayName: str
    avatar: str
    isTyping: bool
    typing: bool
    type: str


class RoomModerationEventDict(TypedDict, total=False):
    """Payload of moderation events (``room-banned``, ``vc:kicked``, ...)."""

    roomId: str
    room: str
    userId: str
    targetUserId: str
    reason: str
    duration: float
    by: UserDict
    until: Timestamp
    expiresAt: Timestamp
    type: str
    kind: str


class IceCandidateDict(TypedDict, total=False):
    """WebRTC ICE candidate payload inside ``rtc:ice-candidate`` events."""

    candidate: str
    sdpMid: Optional[str]
    sdpMLineIndex: Optional[int]
    usernameFragment: Optional[str]


class VoiceSignalDataDict(TypedDict, total=False):
    """SDP/ICE data block used by ``rtc:offer``, ``rtc:answer`` and ice events."""

    type: str
    sdp: str
    candidate: Union[IceCandidateDict, str]
    sdpMid: Optional[str]
    sdpMLineIndex: Optional[int]
    usernameFragment: Optional[str]


# ``from`` is a Python keyword, so the exact wire key is declared with the
# functional TypedDict syntax. Use ``event.get("from")`` to read it.
VoiceEventDict = TypedDict(
    "VoiceEventDict",
    {
        "from": str,
        "to": str,
        "roomId": str,
        "type": str,
        "sdp": str,
        "candidate": Union[IceCandidateDict, str],
        "data": VoiceSignalDataDict,
        "micMuted": bool,
        "kind": str,
        "userId": str,
        "targetUserId": str,
        "reason": str,
        "duration": float,
        "self": VoiceParticipantDict,
        "existingParticipants": List[VoiceParticipantDict],
        "ok": bool,
        "error": str,
    },
    total=False,
)

#: Event names with a known payload shape in :class:`RealtimeEventMap`.
RealtimeEventName = Literal[
    "new-message",
    "typing",
    "typing-start",
    "typing-stop",
    "peer-typing",
    "room-banned",
    "you-were-removed",
    "room-deleted",
    "vc:join",
    "vc:leave",
    "vc:kicked",
    "vc:force-muted",
    "vc:media-forced-off",
    "rtc:offer",
    "rtc:answer",
    "rtc:ice-candidate",
]

#: Maps known realtime event names to their payload shapes.
RealtimeEventMap = TypedDict(
    "RealtimeEventMap",
    {
        "new-message": MessageEventDict,
        "typing": TypingEventDict,
        "typing-start": TypingEventDict,
        "typing-stop": TypingEventDict,
        "peer-typing": TypingEventDict,
        "room-banned": RoomModerationEventDict,
        "you-were-removed": RoomModerationEventDict,
        "room-deleted": RoomModerationEventDict,
        "vc:join": VcJoinAckDict,
        "vc:leave": VoiceEventDict,
        "vc:kicked": RoomModerationEventDict,
        "vc:force-muted": RoomModerationEventDict,
        "vc:media-forced-off": RoomModerationEventDict,
        "rtc:offer": VoiceEventDict,
        "rtc:answer": VoiceEventDict,
        "rtc:ice-candidate": VoiceEventDict,
    },
    total=False,
)

#: Union of the named realtime payloads.
RealtimeEvent = Union[
    MessageEventDict,
    TypingEventDict,
    RoomModerationEventDict,
    VoiceEventDict,
    VcJoinAckDict,
]
