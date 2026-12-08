"""Reply chain prevention automod component.
Prevents users from chain replying media messages (attachments, embeds or stickers)."""

from __future__ import annotations
from dataclasses import dataclass
from typing import ClassVar
from discord import Guild, Message, Member
from collections import OrderedDict
import time
import discord

from src.automod_models import (
    AutomodResponse,
    BotAction,
    DeleteAction,
    MessageAction,
    OrderedSet,
    BaseAutomodComponentConfig,
    BaseAutomodMemoryManager,
    BaseAutomodComponent,
    BaseChannelManager
)

@dataclass
class ReplyChainPreventionComponentConfig(BaseAutomodComponentConfig):
    """Prevents linear reply chains of media messages (attachments, embeds or stickers).
    A chain is M1 <- M2 <- M3 ... where each message contains media and replies to the previous one.
    Several replies to the same message (M1 <- M2, M1 <- M3) are separate chains and do not add up.
    Arguments:
        max_chain_length (int) : maximum amount of media messages allowed in a single chain
        duration (float) : seconds a media message is remembered as a possible chain link"""

    DEFAULT_MSG_RESPONSE = ("<@{user_id}>, please don't chain media replies! "
        "Maximum {max_chain_length} media messages per reply chain.")
    COMPONENT_KEY: ClassVar[str] = "reply_chain_prevention"
    RESPONSE_PLACEHOLDERS: ClassVar[tuple[str, ...]] = ("user_id", "max_chain_length", "duration")

    max_chain_length : int
    duration : float

    @classmethod
    def get_default(cls, guild_id: str) -> ReplyChainPreventionComponentConfig:
        return cls(
            guild_id= guild_id,
            is_global= True,
            enabled = True,
            affected_channels= OrderedSet(),
            ignored_channels= OrderedSet(),
            logging_channel = None,
            ignored_roles= OrderedSet(),
            actions=[
                DeleteAction(),
                MessageAction(response_template=cls.DEFAULT_MSG_RESPONSE),
            ],
            max_chain_length= 3,
            duration= 600,
        )

    def to_dict(self) -> dict:
        return {
            "guild_id": self.guild_id,
            "is_global": self.is_global,
            "enabled" : self.enabled,
            "affected_channels": list(self.affected_channels),
            "ignored_channels": list(self.ignored_channels),
            "ignored_roles": list(self.ignored_roles),
            "logging_channel" : self.logging_channel,
            "actions": [action.to_dict() for action in self.actions],
            "max_chain_length": self.max_chain_length,
            "duration": self.duration,
        }

    @classmethod
    def from_dict(cls, config_dict: dict) -> ReplyChainPreventionComponentConfig:
        if not isinstance(config_dict, dict):
            raise ValueError("ChainPreventionComponentConfig.from_dict expects a dictionary.")

        required_keys = {
            "guild_id",
            "is_global",
            "enabled",
            "affected_channels",
            "ignored_channels",
            "logging_channel",
            "ignored_roles",
            "actions",
            "max_chain_length",
            "duration",
        }
        missing_keys = sorted(required_keys - config_dict.keys())
        if missing_keys:
            raise ValueError(f"Missing required config keys: {', '.join(missing_keys)}")

        return cls(
            guild_id=str(config_dict["guild_id"]),
            is_global=bool(config_dict["is_global"]),
            enabled = bool(config_dict['enabled']),
            affected_channels=OrderedSet(config_dict.get("affected_channels", [])),
            ignored_channels=OrderedSet(config_dict.get("ignored_channels", [])),
            logging_channel = config_dict.get("logging_channel", None),
            ignored_roles=OrderedSet(config_dict.get("ignored_roles", [])),
            actions=BotAction.list_from_dict(config_dict["actions"]),
            max_chain_length=int(config_dict["max_chain_length"]),
            duration=float(config_dict["duration"]),
        )

    def format_unique_config_display(self) -> str:
        return (f"**Max Chain Length:** `{self.max_chain_length}` media messages\n"
                f"**Chain Memory:** `{self.duration}` seconds")


class ChannelReplyChainTracker(BaseChannelManager):
    """Keeps track of the reply chain depth of recent media messages within a single channel."""

    def __init__(self, channel_id: str, config: ReplyChainPreventionComponentConfig):
        super().__init__(channel_id, config)
        self.config: ReplyChainPreventionComponentConfig
        self.chains: OrderedDict[str, tuple[float, int]] = OrderedDict() # message_id -> (timestamp, chain depth)

    def _evict_expired(self) -> None:
        """Forget media messages older than duration seconds. Insertion order is chronological."""
        now = time.time()
        while self.chains and (now - next(iter(self.chains.values()))[0]) > self.config.duration:
            self.chains.popitem(last=False)

    def forget_message(self, message_id: str) -> bool:
        """Removes a deleted message from the chains. Replies to it start a new chain afterwards,
        messages already replying to it keep their depth."""
        return self.chains.pop(message_id, None) is not None

    def process_message(self, message_id: str, replied_to_id: str | None, is_immune: bool) -> bool:
        """Processes an incoming media message.

        Returns True if the message extends a chain past the limit (should be blocked), False otherwise.
        Immune users are never flagged, but their messages still count as chain links."""
        self._evict_expired()

        parent = self.chains.get(replied_to_id) if replied_to_id else None
        depth = parent[1] + 1 if parent else 1

        if depth > self.config.max_chain_length and not is_immune:
            return True # Blocked messages get deleted, so they are not recorded as a link

        self.chains[message_id] = (time.time(), depth)
        return False


class ReplyChainPreventionComponent(
    BaseAutomodComponent[ChannelReplyChainTracker, ReplyChainPreventionComponentConfig]
):
    """Automod that prevents users from chain replying media messages in the watched channels."""
    COMPONENT_KEY: ClassVar[str] = ReplyChainPreventionComponentConfig.COMPONENT_KEY
    def __init__(
        self,
        config: ReplyChainPreventionComponentConfig | None,
        guild: Guild,
        memory: BaseAutomodMemoryManager,
    ) -> None:
        if config is None:
            config = ReplyChainPreventionComponentConfig.get_default(str(guild.id))
        super().__init__(config, guild, memory)

    @classmethod
    async def create(
        cls,
        guild: Guild,
        memory: BaseAutomodMemoryManager,
    ) -> ReplyChainPreventionComponent:
        config = await memory.global_get_config(
            str(guild.id),
            ReplyChainPreventionComponentConfig,
        )
        return cls(config,guild, memory)

    def add_manager(self, channel_id: str):
        self.channels[channel_id] = ChannelReplyChainTracker(
            str(channel_id),
            self.config
        )

    def check_for_media(self, message: Message) -> bool:
        return bool(message.attachments or message.embeds or message.stickers)

    def get_replied_to_id(self, message: Message) -> str | None:
        "Returns the id of the message being replied to. Forwards and other references are ignored."
        if message.type != discord.MessageType.reply or message.reference is None:
            return None
        if message.reference.message_id is None:
            return None
        return str(message.reference.message_id)

    async def _process_valid_message(
        self,
        channel_manager: ChannelReplyChainTracker,
        user: Member,
        message: Message,
        is_immune: bool
    ) -> AutomodResponse:

        # Text-only messages are never part of a chain, which also breaks any chain they reply to
        if not self.check_for_media(message):
            return AutomodResponse(False, "Message has no media", None, None)

        has_triggered = channel_manager.process_message(
            str(message.id),
            self.get_replied_to_id(message),
            is_immune
        )

        if has_triggered:
            return AutomodResponse(
                True,
                "Chain of reply threshhold was exceeded",
                list(self.config.actions),
                self.config.logging_channel,
                {
                    "user_id": str(user.id),
                    "max_chain_length": self.config.max_chain_length,
                    "duration": self.config.duration,
                },
            )
        return AutomodResponse(
            False,
            "User did not trigger the automod",
            None,
            None
        )
