"""Platform adapter contract. Each platform is its own module."""
from __future__ import annotations

from dataclasses import dataclass, field


class PlatformError(Exception):
    pass


class RateLimited(PlatformError):
    """Platform asked us to slow down (e.g. Telegram FloodWait)."""

    def __init__(self, seconds: int, message: str = ""):
        super().__init__(message or f"Hız sınırı: {seconds} sn beklenmeli")
        self.seconds = seconds


class SecurityWarning(PlatformError):
    """Spam / ban / security signal: the platform's automation stops until a human resumes it."""


class NotMember(PlatformError):
    """The account is not in the group: joining (and any captcha) is left to the user."""


class NotAllowed(PlatformError):
    """The group does not let this account write (or send links/media)."""


class ManualOnly(PlatformError):
    """The platform has no permitted way to post automatically."""


@dataclass
class Candidate:
    platform: str
    external_id: str
    name: str
    url: str | None = None
    members: int | None = None
    kind: str = "group"
    description: str | None = None
    language: str | None = None


@dataclass
class GroupDetails:
    description: str | None = None
    rules_text: str | None = None
    members: int | None = None
    activity_per_week: float | None = None
    is_member: bool | None = None
    can_send_messages: bool | None = None
    can_send_links: bool | None = None
    can_send_media: bool | None = None
    kind: str | None = None
    recent_texts: list[str] = field(default_factory=list)


@dataclass
class PublishResult:
    message_id: str | None
    url: str | None


@dataclass
class Engagement:
    views: int | None
    reactions: int | None
    replies: int | None


class PlatformAdapter:
    name = "base"
    supports_discovery = False
    supports_auto_post = False
    supports_engagement = False
    cost_per_action_tl = 0.0   # any adapter with a cost is refused by the guard
    manual_reason = ""

    def is_configured(self) -> bool:
        return False

    def discover(self, query: str, limit: int = 20) -> list[Candidate]:
        raise ManualOnly(self.manual_reason)

    def fetch_details(self, group: dict) -> GroupDetails:
        return GroupDetails()

    def publish(self, group: dict, text: str, media_path: str | None) -> PublishResult:
        raise ManualOnly(self.manual_reason)

    def fetch_engagement(self, group: dict, post: dict) -> Engagement:
        return Engagement(None, None, None)


class ManualPlatform(PlatformAdapter):
    """Platforms without a permitted automatic posting route: drafts go to the manual queue."""

    def is_configured(self) -> bool:
        return True
