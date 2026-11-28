"""Route coverage for the session API surface added in 0.2.0.

Each case asserts the exact method, path and JSON body, so a typo in a path or
a renamed field fails here instead of at runtime against the live server.
"""

import json
from datetime import datetime, timezone
from uuid import UUID

from conftest import FakeResponse, FakeSession

from vasl.session import SessionClient


def _call(func, responses=1):
    session = FakeSession([FakeResponse(200, {"data": {}}) for _ in range(responses)])
    client = SessionClient("t", session=session)
    func(client)
    return session.last_call


def _assert(call, method, path, body=None, query=None):
    assert call["method"] == method
    assert path in call["url"]
    if query:
        for part in query:
            assert part in call["url"], f"{part!r} missing from {call['url']}"
    if body is None:
        assert call["data"] in (None, b"")
    else:
        assert json.loads(call["data"]) == body


CASES = [
    (lambda c: c.update_profile(bio="hi"), "PUT", "/user/profile", {"bio": "hi"}),
    (lambda c: c.user_profile("u1"), "GET", "/user/profile/u1"),
    (
        lambda c: c.set_pinned_vasls(["a", "a", "b"]),
        "PUT",
        "/user/profile/pinned-vasls",
        {"fileIds": ["a", "b"]},
    ),
    (
        lambda c: c.leaderboard(limit=5),
        "GET",
        "/user/leaderboard/score",
        None,
        ["limit=5"],
    ),
    (lambda c: c.blocked_users(), "GET", "/user/blocked"),
    (lambda c: c.upload_limits(), "GET", "/app/upload-limits"),
    (
        lambda c: c.vpoints_transactions(2, 10),
        "GET",
        "/vpoints/transactions",
        None,
        ["page=2", "limit=10"],
    ),
    (
        lambda c: c.transfer_vpoints("bob", 50),
        "POST",
        "/vpoints/transfer",
        {"displayName": "bob", "amount": 50},
    ),
    (lambda c: c.notification_tab_counts(), "GET", "/notifications/tab-counts"),
    (lambda c: c.clear_notifications(), "POST", "/notifications/clear-all", {}),
    (
        lambda c: c.activity("like", "c1"),
        "GET",
        "/files/activity",
        None,
        ["type=like", "cursor=c1"],
    ),
    (
        lambda c: c.mark_files_seen("f1"),
        "POST",
        "/files/seen",
        {"fileIds": ["f1"]},
    ),
    (
        lambda c: c.post_text(content="hi"),
        "POST",
        "/files/text",
        {"content": "hi"},
    ),
    (
        lambda c: c.block_user("u1"),
        "POST",
        "/user/u1/block",
        {"block": True},
    ),
    (
        lambda c: c.unblock_user("u1"),
        "POST",
        "/user/u1/block",
        {"block": False},
    ),
    (lambda c: c.like_file("f1"), "POST", "/files/f1/like", {}),
    (
        lambda c: c.vote_file_poll("f1", 2),
        "POST",
        "/files/f1/poll/vote",
        {"optionIndex": 2},
    ),
    (
        lambda c: c.file_comments("f1", limit=3),
        "GET",
        "/files/f1/comments",
        None,
        ["limit=3"],
    ),
    (
        lambda c: c.set_comments_closed("f1", False),
        "PUT",
        "/files/f1/comments-closed",
        {"closed": False},
    ),
    (lambda c: c.stories(), "GET", "/files/stories"),
    (
        lambda c: c.mark_stories_seen(["s1"]),
        "POST",
        "/files/stories/seen",
        {"fileIds": ["s1"]},
    ),
    (
        lambda c: c.vote_story_poll("s1", "st1", 2),
        "POST",
        "/files/stories/s1/polls/st1/vote",
        {"option": 2},
    ),
    (
        lambda c: c.answer_story_question("s1", "q1", "hey"),
        "POST",
        "/files/stories/s1/questions/q1/answer",
        {"text": "hey"},
    ),
    (
        lambda c: c.invite_collab("f1", "u2"),
        "POST",
        "/files/f1/collab",
        {"userId": "u2"},
    ),
    (
        lambda c: c.collab_invites("c1"),
        "GET",
        "/files/collab/invites",
        None,
        ["before=c1"],
    ),
    (
        lambda c: c.delete_message_for_me(["m1", "m1"]),
        "POST",
        "/chat/messages/delete-for-me",
        {"messageIds": ["m1"]},
    ),
    (
        lambda c: c.forward_messages(["m1"], "r2"),
        "POST",
        "/chat/messages/forward",
        {"messageIds": ["m1"], "targetRoomId": "r2"},
    ),
    (
        lambda c: c.react("m1", "fire"),
        "POST",
        "/chat/messages/m1/reactions",
        {"emoji": "fire"},
    ),
    (lambda c: c.unreact("m1"), "DELETE", "/chat/messages/m1/reactions"),
    (
        lambda c: c.reactions("m1", emoji="fire", cursor="c1", limit=10),
        "GET",
        "/chat/messages/m1/reactions",
        None,
        ["emoji=fire", "cursor=c1", "limit=10"],
    ),
    (
        lambda c: c.vote_poll("m1", "o1"),
        "POST",
        "/chat/polls/m1/vote",
        {"options": ["o1"]},
    ),
    (
        lambda c: c.poll_states(["m1", "m2"]),
        "POST",
        "/chat/polls/state",
        {"messageIds": ["m1", "m2"]},
    ),
    (
        lambda c: c.invite_game("r1", "chess"),
        "POST",
        "/chat/games/invite",
        {"roomId": "r1", "gameType": "chess"},
    ),
    (
        lambda c: c.game_move("m1", {"from": "e2"}),
        "POST",
        "/chat/games/m1/move",
        {"move": {"from": "e2"}},
    ),
    (
        lambda c: c.game_move("m1", {"cell": 4}),
        "POST",
        "/chat/games/m1/move",
        {"move": {"cell": 4}},
    ),
    (
        lambda c: c.resign_game("m1"),
        "POST",
        "/chat/games/m1/resign",
        {},
    ),
    (
        lambda c: c.schedule_message(
            "r1", send_at="2026-12-01T10:00:00Z", content="hi", client_id="c1"
        ),
        "POST",
        "/chat/scheduled",
        {
            "roomId": "r1",
            "sendAt": "2026-12-01T10:00:00Z",
            "clientId": "c1",
            "content": "hi",
        },
    ),
    (
        lambda c: c.send_scheduled_now("s1"),
        "POST",
        "/chat/scheduled/s1/send-now",
    ),
    (
        lambda c: c.music_charts("month"),
        "GET",
        "/music-mixes/charts",
        None,
        ["range=month"],
    ),
    (lambda c: c.music_queue(), "GET", "/music/queue"),
    (
        lambda c: c.reorder_playlist("p1", ["a", "b"]),
        "PUT",
        "/music/playlists/p1/reorder",
        {"songIds": ["a", "b"]},
    ),
    (
        lambda c: c.add_playlist_collaborators("p1", ["u1"], silent=True),
        "POST",
        "/music/playlists/p1/collaborators",
        {"userIds": ["u1"], "silent": True},
    ),
    (
        lambda c: c.resong({"songId": "s1"}),
        "POST",
        "/music/resong",
        {"songId": "s1"},
    ),
    (
        lambda c: c.play_event("s1"),
        "POST",
        "/music/play-event",
        {"songId": "s1"},
    ),
    (lambda c: c.room_media("r1"), "GET", "/chat/rooms/r1/media"),
    (
        lambda c: c.leave_room("r1", successor_id="u2"),
        "POST",
        "/chat/rooms/r1/leave",
        {"successorId": "u2"},
    ),
    (
        lambda c: c.set_room_music("r1", "f1"),
        "PUT",
        "/chat/rooms/r1/music",
        {"fileId": "f1"},
    ),
    (lambda c: c.room_call("r1"), "GET", "/calls/room/r1/vc"),
    (lambda c: c.song_detect_status("j1"), "GET", "/files/song-detect/j1"),
]


def test_new_session_routes():
    for case in CASES:
        func, method, path = case[:3]
        body = case[3] if len(case) > 3 else None
        query = case[4] if len(case) > 4 else None
        _assert(_call(func), method, path, body, query)


def test_accept_game_handles_missing_and_string_supports():
    _assert(_call(lambda c: c.accept_game("m1")), "POST", "/chat/games/m1/accept", {})
    _assert(
        _call(lambda c: c.accept_game("m1", "chess")),
        "POST",
        "/chat/games/m1/accept",
        {"supports": ["chess"]},
    )


def test_schedule_message_serialises_datetime_and_generates_client_id():
    call = _call(
        lambda c: c.schedule_message(
            "r1",
            send_at=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
            content="hi",
        )
    )

    body = json.loads(call["data"])
    assert body["sendAt"] == "2026-12-01T10:00:00+00:00"
    assert str(UUID(body["clientId"])) == body["clientId"]
    assert body["roomId"] == "r1"
    assert body["content"] == "hi"


def test_song_detect_posts_the_clip_as_multipart():
    call = _call(lambda c: c.song_detect(b"RIFF", filename="clip.wav"))

    assert call["method"] == "POST"
    assert call["url"].endswith("/files/song-detect")
    assert call["files"]["clip"][0] == "clip.wav"
    assert call["files"]["clip"][1] == b"RIFF"
    assert call["data"] is None


def test_notifications_helper_reuses_the_list_envelope():
    call = _call(lambda c: c.mentions_and_comments(limit=2))
    _assert(call, "GET", "/notifications/mentions_comments", None, ["limit=2"])
