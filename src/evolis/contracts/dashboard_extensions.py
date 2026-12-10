"""Read-only, profile-local Dashboard extension metadata."""

from typing import Literal

from .dashboard_mutations import Count, NonEmpty, WireModel

__all__ = ['ExtensionInventory', 'extension_operations']


class _PromptStatus(WireModel):
    identity: Literal['profile_soul', 'builtin_fallback', 'unavailable']
    system_prompt_configured: bool
    personality_selected: bool


class _Skill(WireModel):
    name: NonEmpty
    source: Literal['profile', 'create_dir', 'external_dir']


class _PluginTool(WireModel):
    name: NonEmpty
    plugin: NonEmpty


class _MCPServer(WireModel):
    name: NonEmpty
    transport: Literal['stdio', 'http', 'unspecified']
    enabled: bool


class _Hook(WireModel):
    source: Literal['gateway', 'plugin', 'shell', 'outbound']
    name: NonEmpty
    event_count: Count


class ExtensionInventory(WireModel):
    scope: Literal['profile_local']
    prompt: _PromptStatus
    skills: list[_Skill]
    uninspected_skill_sources: bool
    builtin_task_tools: list[NonEmpty]
    custom_tools: list[_PluginTool]
    mcp_servers: list[_MCPServer]
    hooks: list[_Hook]


def extension_operations(operation):
    operation('/extensions', 'getExtensions', 'Read safe Profile-local prompt, skill, tool, MCP and hook metadata. '
              'Does not load plugins, evaluate session-specific availability or contact servers. '
              'Operator proxy required.', ExtensionInventory)
