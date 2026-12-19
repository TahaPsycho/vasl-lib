"""Auto re-login, streaming upload progress and typed responses.

Set VASL_TOKEN and optionally VASL_DISPLAY_NAME / VASL_PASSWORD to try it
against a real account. Never hard-code credentials in source code.
"""

from __future__ import annotations

import os
from pathlib import Path

from vasl import SessionClient
from vasl.types import PinnedVaslsDict, TrackDict


def main() -> None:
    client = SessionClient(
        token=os.environ.get("VASL_TOKEN"),
        auto_relogin=bool(os.environ.get("VASL_PASSWORD")),
        display_name=os.environ.get("VASL_DISPLAY_NAME"),
        password=os.environ.get("VASL_PASSWORD"),
    )

    profile = client.me()
    print("signed in as", profile.get("displayName"))

    tracks: list[TrackDict] = client.music_search("test", limit=3)
    for track in tracks:
        meta = track.get("audioMetadata") or {}
        print("-", track.get("name") or meta.get("title"))

    file_path = Path(__file__).with_name("06_auto_relogin_and_streaming.py")
    result = client.upload(
        file_path,
        filename="example.py",
        mime_type="text/x-python",
        progress=lambda sent, total: print(f"\r{sent}/{total} bytes", end=""),
    )
    print("\nuploaded:", result.public_url)

    pinned: PinnedVaslsDict = client.set_pinned_vasls(
        (result.file_id,) if result.file_id else []
    )
    print("pinned:", pinned.get("pinnedVaslIds"))


if __name__ == "__main__":
    main()
