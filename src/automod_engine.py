from discord import Guild, Message
import discord


from src.automod_models import (
    BaseAutomodComponentConfig,
    AutomodResponse,
    AutomodAlert,
    BaseAutomodMemoryManager,
    BaseAutomodComponent,
)

from src.automod_components.image_rate_limiter import ImageRateLimiterComponent
from src.automod_components.reply_chain_prevention import ReplyChainPreventionComponent



class AutomodEngine():

    "Manager of all the automod components for all guilds"
    def __init__(self, memory:BaseAutomodMemoryManager, guilds: list[Guild]) -> None:
        self.memory = memory
        self.guilds = guilds
        print("Guilds:", guilds)
        self.cache : dict[str, dict[str,BaseAutomodComponent]] = {
            # guild_id -> dict of components (Config_key -> component object)
        }
        self.init_all_guilds_automod()
        

    def init_all_guilds_automod(self):
        "Activates the automods of all guilds"

        for guild in self.guilds:

            list_configs = self.memory.sync_get_all_guild_configs(str(guild.id))
            print(f"Config list for {guild.id}: {list_configs}")

            for component in [BaseAutomodComponent.from_config(config, self.memory, guild) for config in list_configs]:
                if str(guild.id) not in self.cache:
                    self.cache[str(guild.id)] = {}
                
                self.cache[str(guild.id)][component.COMPONENT_KEY] = component

    async def enable_component(self, guild: Guild, comp_key: str):
        "Enables the component for that guild"
        from config import ENGINE_CONFIG

        guild_id = str(guild.id)

        if comp_key not in ENGINE_CONFIG["components"]:
            raise KeyError(f"Invalid component key passed: {comp_key}")

        # 1. Retrieve the component
        try:
            guild_components = self.cache[guild_id]
            component  = guild_components[comp_key]
        except KeyError as e:
            return False # component not found, not enabled

        # 2. Check if disabled
        cfg : BaseAutomodComponentConfig = component.config
        if cfg.enabled:
            return False #component already enabled
        
        cfg.enabled = True
        # 3. Update the config + initialize
        await component.update_config(cfg, guild)

        return True

    async def disable_component(self, guild: Guild, comp_key: str):
        "Disables the component for that guild"
        from config import ENGINE_CONFIG

        guild_id = str(guild.id)

        if comp_key not in ENGINE_CONFIG["components"]:
            raise KeyError(f"Invalid component key passed: {comp_key}")

        # 1. Retrieve the component
        try:
            guild_components = self.cache[guild_id]
            component  = guild_components[comp_key]
        except KeyError as e:
            return False # component not found, disabled kinda

        # 2. Check if enabled
        cfg : BaseAutomodComponentConfig = component.config
        if not cfg.enabled:
            return False #component already disabled
        
        cfg.enabled = False
        # 3. Update the config + initialize
        await component.update_config(cfg, guild)

        return True

    async def engine_process_message(
        self,
        message: Message,
        component_keys: set[str] | None = None,
    ) -> AutomodResponse:
        """Functions as a routing to the different components. The engine routes to the respective set of automods assigned to a guild.
        Then the automods themselves route according to channel.
        Every component (or only those in component_keys) processes the message in priority order, so they all keep an accurate memory.
        If several components flag it, the highest priority one is returned and the others are listed as overridden.
        If the returned response deletes the message, all the components are alerted right away."""
        from config import get_component_priority

        guild = message.guild
        if not guild: return AutomodResponse(False, "Message was not received from guild", None, None)
        if not isinstance(message.channel, discord.abc.GuildChannel): return AutomodResponse(False, "Invalid channel", None, None)

        automod_component_dict = self.cache.get(str(guild.id), None)
        if not automod_component_dict: return AutomodResponse(False, "Guild has no automod component running...", None, None)

        flagged_responses : list[AutomodResponse] = []
        for component_key, component in sorted(automod_component_dict.items(), key=lambda item: get_component_priority(item[0])):
            if component_keys is not None and component_key not in component_keys:
                continue
            response = await component.process_message(guild, message.channel, message)
            if response.flagged:
                response.component_key = component_key
                flagged_responses.append(response)

        if not flagged_responses:
            return AutomodResponse(False, "No automod component was triggered", None, None)

        chosen_response = flagged_responses[0] # highest priority, thanks to the sorting
        chosen_response.overridden_components = [response.component_key for response in flagged_responses[1:] if response.component_key]

        # Alert before the cog deletes the message: other messages may be processed while the deletion request is awaited.
        if chosen_response.has_delete_action():
            self.alert_message_deleted(str(guild.id), str(message.channel.id), [str(message.id)], chosen_response.component_key or "engine")

        return chosen_response

    def send_alert(self, guild_id: str, alert: AutomodAlert) -> None:
        "Sends an alert to every component of a guild. Components not watching the channel ignore it."
        for component in self.cache.get(guild_id, {}).values():
            component.handle_alert(alert)

    def alert_message_deleted(self, guild_id: str, channel_id: str, message_ids: list[str], source: str = "external") -> None:
        """Tells the components of a guild that messages were deleted, so they get removed from their memory.
        source is the component key that deleted them, or 'external' for deletions done outside of the automod."""
        self.send_alert(guild_id, AutomodAlert('message_deleted', channel_id, tuple(message_ids), source))

    def get_edit_relevant_component_keys(self, message: Message) -> set[str]:
        """Find enabled components that may flag a message after a later edit."""
        if not message.guild:
            return set()

        components = self.cache.get(str(message.guild.id), {})
        return {
            component.COMPONENT_KEY
            for component in components.values()
            if component.should_reprocess_on_edit(message)
        }


    async def get_guild_components(self, guild_id: str) -> dict[str,BaseAutomodComponent]:
        "Returns a list of components for that guild"
        guild_components = self.cache.get(guild_id, {})
        
        return guild_components

    async def get_guild_configs(self, guild_id: str) -> list[BaseAutomodComponentConfig]:
        "Returns a list of configs for that guild."
        return [component.config for _, component in (await self.get_guild_components(guild_id)).items()]

    async def get_single_config(self, guild_id: str, component_key: str) -> BaseAutomodComponentConfig | None:
        "Retrieves a guild's config"
        from config import get_component_related_class
        ConfigType = get_component_related_class(component_key, 'config_type')
        if not issubclass(ConfigType, BaseAutomodComponentConfig): return None

        config = await self.memory.global_get_config(guild_id, ConfigType)
        return config

    async def set_config(self, guild: Guild, config: BaseAutomodComponentConfig) -> bool:
        "Updates a given config for a given guild. Adds it for the first time if not existing."
        try:
            # Check if guild ids match
            if not (str(guild.id) == config.guild_id):
                raise ValueError("Passed guild object does not match config guild id")

            # Try to update the memory first
            await self.memory.global_set_config(config)

            # Try to create the component instance
            component = BaseAutomodComponent.from_config(config, self.memory, guild)

            # Then try to set the cache
            self.cache.setdefault(config.guild_id, {})[component.COMPONENT_KEY] = component

            return True
        except Exception as e:
            print(f"Ran into an unexpected exception: {e}")
            return False

