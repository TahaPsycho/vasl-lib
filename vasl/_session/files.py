"""Feed posts, comments, stories, collaborations, song detection and uploads."""

from __future__ import annotations

from typing import Any, Callable, List, Optional

from ..models import UploadResult
from ..signing import quote_segment
from ..types import (
    AckDict,
    CommentDict,
    FileDict,
    JsonDict,
    UploadPresignDict,
    VaslDict,
)
from ..uploads import read_source, upload_file
from ..utils import clean_params, data_of, extract_items
from .common import _ids, _read_blob, _SessionMixinBase


class FilesMixin(_SessionMixinBase):
    def feed(self, **params: Any) -> List[VaslDict]:
        """Global feed (``GET /files``)."""

        payload = self.transport.get("/files", params=clean_params(params))
        return extract_items(payload, "files")

    def liked_files(self, **params: Any) -> List[VaslDict]:
        payload = self.transport.get("/files/liked", params=clean_params(params))
        return extract_items(payload, "files")

    def activity(
        self, kind: Optional[str] = None, cursor: Optional[str] = None
    ) -> JsonDict:
        """``GET /files/activity`` — follow/like activity, newest first."""

        return data_of(
            self.transport.get(
                "/files/activity",
                params=clean_params({"type": kind, "cursor": cursor}),
            )
        )

    def mark_files_seen(self, file_ids: Any) -> AckDict:
        """Mark feed posts as viewed (drives the unseen badge)."""

        return self.transport.post("/files/seen", json_body={"fileIds": _ids(file_ids)})

    def mark_following_seen(self, user_ids: Any) -> AckDict:
        return self.transport.post(
            "/files/following/seen", json_body={"userIds": _ids(user_ids)}
        )

    def post_text(self, **fields: Any) -> VaslDict:
        """Create a text vasl (``POST /files/text``) with an opaque body.

        The web client forwards the object it already assembled
        (``createTextPost: (body) => POST /files/text``), so the field names
        are chosen by the caller and never validated or renamed here. Pass
        exactly the keys the server should receive; nothing is added.
        """

        return self.transport.post("/files/text", json_body=fields)

    def refresh_feed(self) -> JsonDict:
        """Ask the server to refresh the feed cache (no body)."""

        return self.transport.post("/files/refresh-feed")

    def presign_thumbnail(self, **fields: Any) -> UploadPresignDict:
        """Presign a thumbnail upload; the app's fields are sent unchanged."""

        return data_of(
            self.transport.post("/files/presign-thumbnail", json_body=fields)
        )

    def cover_frames(self, file_id: str, slide: int = 0) -> JsonDict:
        """Candidate cover frames for a video slide (``GET …/cover-frames``)."""

        return data_of(
            self.transport.get(
                f"/files/{quote_segment(file_id)}/cover-frames",
                params={"slide": slide},
            )
        )

    def cover_frame(self, file_id: str, slide_index: int, at_ms: int) -> JsonDict:
        """Pick a video cover (``{slideIndex, atMs}``)."""

        return data_of(
            self.transport.post(
                f"/files/{quote_segment(file_id)}/cover-frame",
                json_body={"slideIndex": slide_index, "atMs": at_ms},
            )
        )

    def set_feed_pref(self, file_id: str, pref: str) -> JsonDict:
        return data_of(
            self.transport.post(
                f"/feed-prefs/files/{quote_segment(file_id)}",
                json_body={"pref": pref},
            )
        )

    def clear_file_feed_pref(self, file_id: str) -> JsonDict:
        """Remove the preference set on one file (``DELETE …/files/:id``)."""

        return self.transport.delete(f"/feed-prefs/files/{quote_segment(file_id)}")

    def mute_author(self, author_id: str, file_id: Optional[str] = None) -> JsonDict:
        return data_of(
            self.transport.post(
                f"/feed-prefs/authors/{quote_segment(author_id)}",
                json_body=clean_params({"fileId": file_id}),
            )
        )

    def unmute_author(self, author_id: str) -> JsonDict:
        return self.transport.delete(f"/feed-prefs/authors/{quote_segment(author_id)}")

    def feed_prefs(
        self,
        kind: Optional[str] = None,
        before: Optional[str] = None,
        limit: int = 30,
    ) -> JsonDict:
        return data_of(
            self.transport.get(
                "/feed-prefs",
                params=clean_params({"type": kind, "limit": limit, "before": before}),
            )
        )

    def delete_feed_pref_entry(self, pref_id: str) -> JsonDict:
        """Delete one stored feed-pref entry by its own id (``DELETE /feed-prefs/:id``)."""

        return self.transport.delete(f"/feed-prefs/{quote_segment(pref_id)}")

    def clear_feed_prefs(self, types: Any) -> JsonDict:
        return self.transport.delete(
            "/feed-prefs", params={"types": ",".join(_ids(types))}
        )

    def start_video_edit(self, key: str, edit: Any) -> JsonDict:
        return data_of(
            self.transport.post(
                "/files/video-edit", json_body={"key": key, "edit": edit}
            )
        )

    def video_edit_status(self, job_id: str) -> JsonDict:
        return data_of(self.transport.get(f"/files/video-edit/{quote_segment(job_id)}"))

    def cancel_video_edit(self, job_id: str) -> JsonDict:
        return self.transport.delete(f"/files/video-edit/{quote_segment(job_id)}")

    def file(self, file_id: str) -> FileDict:
        return data_of(self.transport.get(f"/files/{quote_segment(file_id)}"))

    def delete_file(self, file_id: str) -> AckDict:
        return self.transport.delete(f"/files/{quote_segment(file_id)}")

    def replace_file_media(self, file_id: str, **fields: Any) -> JsonDict:
        """Replace a post's media record (``PUT /files/:id/media``, JSON).

        The app sends ``mimeType``, ``originalName`` and ``slideIndex`` plus:

        * ``reason="replace"``/``"crop"`` and the new storage ``key``;
        * ``reason="cover"`` and the ``thumbnailKey`` (optional ``coverAtMs``).

        The payload is forwarded unchanged. Replace/crop require a non-empty
        ``key`` and fail before the request when it is missing.
        """

        reason = fields.get("reason")
        if reason in {"replace", "crop"} and not fields.get("key"):
            raise ValueError(f"replace_file_media requires key when reason={reason!r}")
        return data_of(
            self.transport.request_json(
                "PUT", f"/files/{quote_segment(file_id)}/media", json_body=fields
            )
        )

    def share_link(self, file_id: str) -> JsonDict:
        return self.transport.get(f"/files/{quote_segment(file_id)}/share-link")

    def like_file(self, file_id: str) -> AckDict:
        """Toggle a like on a vasl (``POST /files/:id/like``)."""

        return self.transport.post(
            f"/files/{quote_segment(file_id)}/like", json_body={}
        )

    def unlike_file(self, file_id: str) -> AckDict:
        """Remove the like (idempotent ``DELETE``)."""

        return self.transport.delete(f"/files/{quote_segment(file_id)}/like")

    def upvote_file(self, file_id: str) -> AckDict:
        return self.transport.post(
            f"/files/{quote_segment(file_id)}/upvote", json_body={}
        )

    def downvote_file(self, file_id: str) -> AckDict:
        return self.transport.post(
            f"/files/{quote_segment(file_id)}/downvote", json_body={}
        )

    def file_voters(self, file_id: str, **params: Any) -> List[JsonDict]:
        payload = self.transport.get(
            f"/files/{quote_segment(file_id)}/voters", params=clean_params(params)
        )
        return extract_items(payload, "users", "voters")

    def vote_file_poll(self, file_id: str, option_index: int) -> AckDict:
        """Vote on a post's poll; the app sends the zero-based option index."""

        return self.transport.post(
            f"/files/{quote_segment(file_id)}/poll/vote",
            json_body={"optionIndex": option_index},
        )

    def file_revasls(self, file_id: str, **params: Any) -> List[JsonDict]:
        payload = self.transport.get(
            f"/files/{quote_segment(file_id)}/revasls", params=clean_params(params)
        )
        return extract_items(payload, "files", "vasls")

    def revasl_quick(self, file_id: str, **fields: Any) -> VaslDict:
        """Re-vasl a post with no extra text (the app's one-tap button)."""

        return self.transport.post(
            f"/files/{quote_segment(file_id)}/revasl-quick", json_body=fields
        )

    def file_source(self, file_id: str, slide: int = 0) -> bytes:
        """Download the original source bytes (``GET …/source`` returns a blob).

        The app requests this route with ``responseType: "blob"``; it is not a
        JSON endpoint, so the response body is returned unchanged as bytes.
        """

        response = self.transport.request(
            "GET",
            f"/files/{quote_segment(file_id)}/source",
            params={"slide": slide},
            stream=True,
        )
        return _read_blob(response)

    # -- comments ----------------------------------------------------------

    def file_comments(self, file_id: str, **params: Any) -> List[CommentDict]:
        payload = self.transport.get(
            f"/files/{quote_segment(file_id)}/comments", params=clean_params(params)
        )
        return extract_items(payload, "comments")

    def comment_file(self, file_id: str, text: str, **extra: Any) -> JsonDict:
        """Comment on a vasl.

        The app sends ``{content, parentId, stickerUrl, mentions}`` plus an
        optional ``media`` object; ``extra`` reaches the body unchanged, so
        either shape is sent as given.
        """

        body = {"content": text}
        body.update(extra)
        body["content"] = text
        return self.transport.post(
            f"/files/{quote_segment(file_id)}/comments", json_body=body
        )

    def delete_comment(self, file_id: str, comment_id: str) -> JsonDict:
        return self.transport.delete(
            f"/files/{quote_segment(file_id)}/comments/{quote_segment(comment_id)}"
        )

    def like_comment(self, file_id: str, comment_id: str) -> JsonDict:
        return self.transport.post(
            f"/files/{quote_segment(file_id)}/comments/"
            f"{quote_segment(comment_id)}/like",
            json_body={},
        )

    def pin_comment(self, file_id: str, comment_id: str) -> JsonDict:
        return self.transport.post(
            f"/files/{quote_segment(file_id)}/comments/{quote_segment(comment_id)}/pin",
            json_body={},
        )

    def unpin_comment(self, file_id: str, comment_id: str) -> JsonDict:
        return self.transport.delete(
            f"/files/{quote_segment(file_id)}/comments/{quote_segment(comment_id)}/pin"
        )

    def set_comment_reaction(
        self, file_id: str, comment_id: str, reaction: str
    ) -> JsonDict:
        return self.transport.request_json(
            "PUT",
            f"/files/{quote_segment(file_id)}/comments/"
            f"{quote_segment(comment_id)}/reaction",
            json_body={"reaction": str(reaction)},
        )

    def set_comments_closed(self, file_id: str, closed: bool = True) -> JsonDict:
        return self.transport.request_json(
            "PUT",
            f"/files/{quote_segment(file_id)}/comments-closed",
            json_body={"closed": bool(closed)},
        )

    def comment_media_presign(self, file_id: str, **fields: Any) -> JsonDict:
        """Presign a comment attachment (pass the app's presign fields).

        The response is passed through unchanged; this route differs from the
        file upload route, so keep the raw payload.
        """

        return self.transport.post(
            f"/files/{quote_segment(file_id)}/comments/media/presign",
            json_body=fields,
        )

    # -- stories -----------------------------------------------------------

    def stories(self) -> JsonDict:
        """``GET /files/stories`` — the stories rail for the current user."""

        return data_of(self.transport.get("/files/stories"))

    def user_stories(self, user_id: str) -> JsonDict:
        return data_of(
            self.transport.get(f"/files/stories/user/{quote_segment(user_id)}")
        )

    def story_archive(self, **params: Any) -> JsonDict:
        return data_of(
            self.transport.get("/files/stories/archive", params=clean_params(params))
        )

    def mark_stories_seen(self, file_ids: Any) -> JsonDict:
        return self.transport.post(
            "/files/stories/seen", json_body={"fileIds": _ids(file_ids)}
        )

    def story_viewers(self, story_id: str, **params: Any) -> JsonDict:
        return data_of(
            self.transport.get(
                f"/files/stories/{quote_segment(story_id)}/viewers",
                params=clean_params(params),
            )
        )

    def story_poll(
        self, story_id: str, sticker_id: str, before: Optional[str] = None
    ) -> JsonDict:
        return data_of(
            self.transport.get(
                f"/files/stories/{quote_segment(story_id)}/polls/"
                f"{quote_segment(sticker_id)}",
                params=clean_params({"before": before}),
            )
        )

    def vote_story_poll(self, story_id: str, sticker_id: str, option: Any) -> JsonDict:
        return self.transport.post(
            f"/files/stories/{quote_segment(story_id)}/polls/"
            f"{quote_segment(sticker_id)}/vote",
            json_body={"option": option},
        )

    def story_question(
        self, story_id: str, question_id: str, before: Optional[str] = None
    ) -> JsonDict:
        return data_of(
            self.transport.get(
                f"/files/stories/{quote_segment(story_id)}/questions/"
                f"{quote_segment(question_id)}",
                params=clean_params({"before": before}),
            )
        )

    def answer_story_question(
        self, story_id: str, question_id: str, text: str
    ) -> JsonDict:
        """Answer a story question; the client sends exactly ``{"text": …}``."""

        return self.transport.post(
            f"/files/stories/{quote_segment(story_id)}/questions/"
            f"{quote_segment(question_id)}/answer",
            json_body={"text": str(text)},
        )

    def story_comments(self, story_id: str, **params: Any) -> List[JsonDict]:
        payload = self.transport.get(
            f"/files/stories/{quote_segment(story_id)}/comments",
            params=clean_params(params),
        )
        return extract_items(payload, "comments")

    def comment_story(self, story_id: str, text: str, **extra: Any) -> JsonDict:
        body = {"content": text}
        body.update(extra)
        body["content"] = text
        return self.transport.post(
            f"/files/stories/{quote_segment(story_id)}/comments", json_body=body
        )

    def delete_story_comment(self, story_id: str, comment_id: str) -> JsonDict:
        return self.transport.delete(
            f"/files/stories/{quote_segment(story_id)}/comments/"
            f"{quote_segment(comment_id)}"
        )

    def story_sticker_results(self, story_id: str, sticker_id: str) -> JsonDict:
        return data_of(
            self.transport.get(
                f"/files/stories/{quote_segment(story_id)}/stickers/"
                f"{quote_segment(sticker_id)}/results"
            )
        )

    def tap_story_sticker(
        self, story_id: str, sticker_id: str, **fields: Any
    ) -> JsonDict:
        return self.transport.post(
            f"/files/stories/{quote_segment(story_id)}/stickers/"
            f"{quote_segment(sticker_id)}/tap",
            json_body=fields,
        )

    def remind_story_countdown(self, story_id: str, countdown_id: str) -> JsonDict:
        return self.transport.post(
            f"/files/stories/{quote_segment(story_id)}/countdowns/"
            f"{quote_segment(countdown_id)}/remind",
            json_body={},
        )

    # -- collaborations ----------------------------------------------------

    def invite_collab(self, file_id: str, user_id: str) -> JsonDict:
        """Invite a co-author to a post (``POST /files/:id/collab``)."""

        return self.transport.post(
            f"/files/{quote_segment(file_id)}/collab",
            json_body={"userId": str(user_id)},
        )

    def accept_collab(self, file_id: str) -> JsonDict:
        return self.transport.post(
            f"/files/{quote_segment(file_id)}/collab/accept", json_body={}
        )

    def decline_collab(self, file_id: str) -> JsonDict:
        return self.transport.post(
            f"/files/{quote_segment(file_id)}/collab/decline", json_body={}
        )

    def remove_collab(self, file_id: str) -> JsonDict:
        return self.transport.delete(f"/files/{quote_segment(file_id)}/collab")

    def collab_invites(self, before: Optional[str] = None) -> JsonDict:
        return data_of(
            self.transport.get(
                "/files/collab/invites", params=clean_params({"before": before})
            )
        )

    # -- song detection ----------------------------------------------------

    def song_detect(self, clip: Any, *, filename: Optional[str] = None) -> JsonDict:
        """Fingerprint a short audio clip; poll :meth:`song_detect_status`."""

        if filename is None and isinstance(clip, (bytes, bytearray)):
            filename = "clip.wav"
        data, name, detected = read_source(clip, filename)
        response = self.transport.request(
            "POST",
            "/files/song-detect",
            files={"clip": (name, data, detected)},
            timeout=30,
        )
        return data_of(response.json())

    def song_detect_status(self, job_id: str) -> JsonDict:
        return data_of(
            self.transport.get(f"/files/song-detect/{quote_segment(job_id)}")
        )

    def upload(
        self,
        path_or_bytes: Any,
        *,
        filename: Optional[str] = None,
        mime_type: Optional[str] = None,
        progress: Optional[Callable[[int, int], Any]] = None,
        retries: int = 3,
    ) -> UploadResult:
        """Presign → PUT → finalize an upload and return its file id and URL.

        The server throttles media finalization (~one per three minutes); a
        ``429`` here means the object reached storage but has no file record.
        ``progress`` is called as ``progress(sent, total)`` during the storage
        PUT, which is retried up to ``retries`` times on transient failures.
        """

        return upload_file(
            self.transport,
            path_or_bytes,
            presign_path="/files/presign-upload",
            finalize_path="/files/finalize-upload",
            filename=filename,
            mime_type=mime_type,
            progress=progress,
            retries=retries,
        )
