"""Profile, social graph, vpoints, notifications and app metadata."""

from __future__ import annotations

from typing import Any, List

from ..signing import quote_segment
from ..utils import clean_params, data_of, extract_items
from .common import _ids


class SocialMixin:
    def me(self) -> Any:
        return self.transport.get("/user/profile")

    def update_profile(self, **fields: Any) -> Any:
        """``PUT /user/profile`` — update the editable profile fields."""

        return self.transport.request_json("PUT", "/user/profile", json_body=fields)

    def user_profile(self, identifier: str) -> Any:
        """Public profile by user id or display name."""

        return data_of(self.transport.get(f"/user/profile/{quote_segment(identifier)}"))

    def profile_photos(self, user_id: str) -> List[Any]:
        payload = self.transport.get(f"/user/profile/{quote_segment(user_id)}/photos")
        return extract_items(payload, "photos")

    def pinned_vasls(self, user_id: str) -> List[Any]:
        payload = self.transport.get(f"/user/{quote_segment(user_id)}/pinned-vasls")
        return extract_items(payload, "files", "vasls")

    def set_pinned_vasls(self, file_ids: Any) -> Any:
        """Pin vasls on the profile; the server keeps the order."""

        return self.transport.request_json(
            "PUT", "/user/profile/pinned-vasls", json_body={"fileIds": _ids(file_ids)}
        )

    def set_display_name(self, name: str) -> Any:
        """Change the account display name (``PUT /user/profile/display-name``)."""

        return data_of(
            self.transport.request_json(
                "PUT", "/user/profile/display-name", json_body={"displayName": name}
            )
        )

    def chat_folders(self) -> Any:
        return data_of(self.transport.get("/user/chat-folders"))

    def set_chat_pins(self, room_ids: Any) -> Any:
        """Replace the pinned chat list (``PUT /user/chat-pins``)."""

        return data_of(
            self.transport.request_json(
                "PUT",
                "/user/chat-pins",
                json_body={"pinnedChatRoomIds": _ids(room_ids)},
            )
        )

    def reorder_chat_tabs(self, tab_ids: Any) -> Any:
        return data_of(
            self.transport.request_json(
                "PUT",
                "/user/chat-tabs/reorder",
                json_body={"orderedTabIds": _ids(tab_ids)},
            )
        )

    def referral(self) -> Any:
        return data_of(self.transport.get("/user/referral"))

    def themes_mine(self) -> Any:
        """Themes created by this account (``GET /themes/mine``)."""

        return data_of(self.transport.get("/themes/mine"))

    def leaderboard(self, **params: Any) -> Any:
        """``GET /user/leaderboard/score``."""

        payload = self.transport.get(
            "/user/leaderboard/score", params=clean_params(params)
        )
        return data_of(payload)

    def search_uploaders(self, query: str, **params: Any) -> List[Any]:
        payload = self.transport.get(
            "/user/search-uploaders", params=clean_params({"q": query, **params})
        )
        return extract_items(payload, "users")

    def _set_blocked(self, user_id: str, blocked: bool) -> Any:
        """Set the block flag for one user (``POST /user/:id/block``)."""

        return self.transport.post(
            f"/user/{quote_segment(user_id)}/block", json_body={"block": blocked}
        )

    def block_user(self, user_id: str) -> Any:
        """Block a user (``{"block": true}``)."""

        return self._set_blocked(user_id, True)

    def unblock_user(self, user_id: str) -> Any:
        """Unblock a user.

        The server exposes one toggle route, not two: unblocking is the same
        ``POST`` with ``{"block": false}`` (the web client's ``toggleBlock``),
        so this does not use ``DELETE``.
        """

        return self._set_blocked(user_id, False)

    def blocked_users(self, **params: Any) -> List[Any]:
        payload = self.transport.get("/user/blocked", params=clean_params(params))
        return extract_items(payload, "users")

    def upload_limits(self) -> Any:
        """``GET /app/upload-limits`` — per-file and daily ceilings."""

        return self.transport.get("/app/upload-limits")

    def user_by_mention(self, display_name: str) -> Any:
        """Resolve ``@name`` exactly like the chat mention picker."""

        wanted = str(display_name or "").lstrip("@")
        payload = self.transport.get("/chat/users/mention-search", params={"q": wanted})
        items = extract_items(payload, "users")
        if items:
            for item in items:
                if str(item.get("displayName", "")).lower() == wanted.lower():
                    return item
            return items[0]
        return data_of(payload)

    def app_config(self) -> Any:
        return self.transport.get("/app/config")

    def vpoints_balance(self) -> Any:
        return self.transport.get("/vpoints/balance")

    def vpoints_config(self) -> Any:
        return data_of(self.transport.get("/vpoints/config"))

    def vpoints_transactions(self, page: int = 1, limit: int = 20) -> Any:
        return data_of(
            self.transport.get(
                "/vpoints/transactions", params={"page": page, "limit": limit}
            )
        )

    def vpoints_top_buyers(self) -> Any:
        return data_of(self.transport.get("/vpoints/top-buyers"))

    def topup_vpoints(self, vpoints: int) -> Any:
        """Start a top-up request for ``vpoints`` credits."""

        return self.transport.post(
            "/vpoints/topup", json_body={"vpoints": int(vpoints)}
        )

    def active_topup(self) -> Any:
        return data_of(self.transport.get("/vpoints/topup/active"))

    def cancel_topup(self, topup_id: str) -> Any:
        return self.transport.post(
            f"/vpoints/topup/{quote_segment(topup_id)}/cancel", json_body={}
        )

    def transfer_vpoints(self, display_name: str, amount: int) -> Any:
        """Send credits to another account by display name."""

        return self.transport.post(
            "/vpoints/transfer",
            json_body={"displayName": display_name, "amount": int(amount)},
        )

    def notifications(self, **params: Any) -> List[Any]:
        return self._notification_list("/notifications", **params)

    def _notification_list(self, path: str, **params: Any) -> List[Any]:
        payload = self.transport.get(path, params=clean_params(params))
        return extract_items(payload, "notifications")

    def notification_tab_counts(self) -> Any:
        """Unread badges per notifications tab (``GET /notifications/tab-counts``)."""

        return data_of(self.transport.get("/notifications/tab-counts"))

    def mentions_and_comments(self, **params: Any) -> List[Any]:
        return self._notification_list("/notifications/mentions_comments", **params)

    def votes_and_likes(self, **params: Any) -> List[Any]:
        return self._notification_list("/notifications/votes_likes", **params)

    def new_vaslers(self, **params: Any) -> List[Any]:
        return self._notification_list("/notifications/new_vasler", **params)

    def clear_notifications(self) -> Any:
        return self.transport.post("/notifications/clear-all", json_body={})

    def delete_notifications(self, ids: Any) -> Any:
        return self.transport.post(
            "/notifications/delete", json_body={"ids": _ids(ids)}
        )

    def restore_notifications(self, ids: Any) -> Any:
        return self.transport.post(
            "/notifications/restore", json_body={"ids": _ids(ids)}
        )
