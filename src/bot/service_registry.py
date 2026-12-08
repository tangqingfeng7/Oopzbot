from dataclasses import dataclass

from bot.access import CommandAccessService
from bot.command_router import CommandRouter
from bot.command_runtime import CommandRuntimeView
from bot.common_commands import CommonCommandService
from bot.help_service import ChatInteractionService, HelpService
from bot.member_service import MemberService
from bot.mention_router import MentionCommandRouter
from bot.message_service import CommandMessageService
from bot.moderation_service import ModerationService
from bot.recall_scheduler import MessageRecallScheduler
from bot.recall_service import MessageLookupService, RecallService
from bot.role_service import RoleService
from bot.selection_service import SelectionService
from bot.setup_service import SetupService
from bot.slash_router import SlashCommandRouter
from bot.target_resolution import TargetResolutionService
from music.command_service import MusicCommandService
from plugin_host.management_service import PluginManagementService


@dataclass(frozen=True)
class RoutingServices:
    access: CommandAccessService
    message: CommandMessageService
    command: CommandRouter
    mention: MentionCommandRouter
    slash: SlashCommandRouter


@dataclass(frozen=True)
class InteractionServices:
    chat: ChatInteractionService
    common: CommonCommandService
    help: HelpService
    music: MusicCommandService
    selection: SelectionService
    setup: SetupService


@dataclass(frozen=True)
class CommunityServices:
    member: MemberService
    role: RoleService
    target_resolution: TargetResolutionService


@dataclass(frozen=True)
class SafetyServices:
    moderation: ModerationService
    recall: RecallService
    message_lookup: MessageLookupService
    recall_scheduler: MessageRecallScheduler


@dataclass(frozen=True)
class PluginServices:
    management: PluginManagementService


@dataclass(frozen=True)
class CommandServiceRegistry:
    routing: RoutingServices
    interaction: InteractionServices
    community: CommunityServices
    safety: SafetyServices
    plugins: PluginServices


def _build_routing_services(runtime: CommandRuntimeView) -> RoutingServices:
    return RoutingServices(
        access=CommandAccessService(runtime),
        message=CommandMessageService(runtime),
        command=CommandRouter(runtime),
        mention=MentionCommandRouter(runtime),
        slash=SlashCommandRouter(runtime),
    )


def _build_interaction_services(runtime: CommandRuntimeView) -> InteractionServices:
    return InteractionServices(
        chat=ChatInteractionService(runtime),
        common=CommonCommandService(runtime),
        help=HelpService(runtime),
        music=MusicCommandService(runtime),
        selection=SelectionService(),
        setup=SetupService(runtime),
    )


def _build_community_services(runtime: CommandRuntimeView) -> CommunityServices:
    return CommunityServices(
        member=MemberService(runtime),
        role=RoleService(runtime),
        target_resolution=TargetResolutionService(runtime),
    )


def _build_safety_services(runtime: CommandRuntimeView) -> SafetyServices:
    return SafetyServices(
        moderation=ModerationService(runtime),
        recall=RecallService(runtime),
        message_lookup=MessageLookupService(runtime),
        recall_scheduler=MessageRecallScheduler(runtime),
    )


def _build_plugin_services(runtime: CommandRuntimeView) -> PluginServices:
    return PluginServices(
        management=PluginManagementService(runtime),
    )


def build_command_service_registry(runtime: CommandRuntimeView) -> CommandServiceRegistry:
    return CommandServiceRegistry(
        routing=_build_routing_services(runtime),
        interaction=_build_interaction_services(runtime),
        community=_build_community_services(runtime),
        safety=_build_safety_services(runtime),
        plugins=_build_plugin_services(runtime),
    )
