from dataclasses import dataclass

from application.services.community.member_service import MemberService
from application.services.community.role_service import RoleService
from application.services.community.target_resolution_service import TargetResolutionService
from application.services.interaction.common_command_service import CommonCommandService
from application.services.interaction.help_service import ChatInteractionService, HelpService
from application.services.interaction.music_command_service import MusicCommandService
from application.services.interaction.selection_service import SelectionService
from application.services.interaction.setup_service import SetupService
from application.services.plugins.plugin_management_service import PluginManagementService
from application.services.routing.command_access_service import CommandAccessService
from application.services.routing.command_message_service import CommandMessageService
from application.services.routing.command_router import CommandRouter
from application.services.routing.mention_command_router import MentionCommandRouter
from application.services.routing.slash_command_router import SlashCommandRouter
from application.services.runtime import CommandRuntimeView
from application.services.safety.message_recall_scheduler import MessageRecallScheduler
from application.services.safety.moderation_service import ModerationService
from application.services.safety.recall_service import MessageLookupService, RecallService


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
