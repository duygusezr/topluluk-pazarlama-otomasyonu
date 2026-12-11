from pathlib import Path

from .base import Engagement, GroupDetails, PlatformAdapter
from .browser_agent import AGENTS, ChromeTelegram
from .manual import Discord, Facebook, LinkedIn, Reddit
from .telegram import Telegram


class TelegramRoute(PlatformAdapter):
    """Telegram through its API when logged in; otherwise, when the panel switch is on, through Telegram Web
    with the Chrome browser tools (each such post needs a panel approval, like the other browser platforms)."""
    name = "telegram"
    supports_discovery = True
    supports_auto_post = True

    def __init__(self, api: Telegram, web):
        self.api = api
        self.web = web

    def _web(self) -> bool:
        return not self.api.is_configured() and self.web.supports_auto_post

    @property
    def supports_engagement(self) -> bool:  # type: ignore[override]
        return self.api.is_configured()

    @property
    def manual_reason(self) -> str:  # type: ignore[override]
        if self._web():
            return "Ajan + Chrome ile Telegram Web üzerinden paylaşılır (her gönderi panel onayıyla)"
        return ("Telegram bağlı değil: `python -m kpo.telegram_login` ile giriş yapın ya da Ayarlar'dan "
                "ajan ile Telegram Web'i açın.")

    def is_configured(self) -> bool:
        return self.api.is_configured() or (self.web.supports_auto_post and self.web.is_configured())

    def discover(self, query, limit=20):
        return self.api.discover(query, limit) if self.api.is_configured() else []

    def fetch_details(self, group):
        return self.api.fetch_details(group) if self.api.is_configured() else GroupDetails()

    def fetch_engagement(self, group, post):
        return self.api.fetch_engagement(group, post) if self.api.is_configured() else Engagement(None, None, None)

    def publish(self, group, text, media_path):
        return self.web.publish(group, text, media_path) if self._web() else self.api.publish(group, text, media_path)

    # Agent-only abilities exist only while Telegram Web is the route (code checks them with hasattr)
    def __getattr__(self, name):
        if name in ("join", "find_post", "slow") and self.__dict__.get("web") is not None and self._web():
            return getattr(self.web, name)
        raise AttributeError(name)

    @property
    def on_step(self):
        if self._web():
            return self.web.on_step
        raise AttributeError("on_step")

    @on_step.setter
    def on_step(self, value):
        self.web.on_step = value


def build_adapters(data_dir: str, settings_fn=None) -> dict:
    if settings_fn:
        work = Path(data_dir) / "agent_workdir"
        return {"telegram": TelegramRoute(Telegram(data_dir), ChromeTelegram(settings_fn, work)),
                **{p: cls(settings_fn, work) for p, cls in AGENTS.items()}}
    return {"telegram": Telegram(data_dir), "facebook": Facebook(), "linkedin": LinkedIn(),
            "discord": Discord(), "reddit": Reddit()}
