"""The desktop app's version and the names the browser knows it by.

APP_VERSION is what the native host reports in its handshake and what the updater compares against the
release feed; the release workflow refuses a tag that doesn't match it.
"""

APP_VERSION = "0.1.0"

# Handshake (apps/extension/lib/native/protocol.ts): the protocol range this host speaks, and the
# oldest extension it still works with.
PROTOCOL_MIN = 1
PROTOCOL_MAX = 1
MIN_EXTENSION_VERSION = "0.1.0"

HOST_NAME = "com.justcreate.app"  # must match HOST_NAME in protocol.ts
APP_NAME = "JustCreate"

CHROME_UPDATE_URL = "https://clients2.google.com/service/update2/crx"
EDGE_UPDATE_URL = "https://edge.microsoft.com/extensionwebstorebase/v1/crx"


def parse_version(value: str) -> tuple[int, int, int]:
    """"1.2.3", "v1.2", "1.2.3-beta" → (1, 2, 3) / (1, 2, 0); anything unreadable counts as 0."""
    parts = value.strip().lstrip("vV").replace("+", "-").split("-")[0].split(".")
    nums = []
    for part in parts[:3]:
        digits = "".join(ch for ch in part if ch.isdigit())
        nums.append(int(digits) if digits else 0)
    while len(nums) < 3:
        nums.append(0)
    return nums[0], nums[1], nums[2]
