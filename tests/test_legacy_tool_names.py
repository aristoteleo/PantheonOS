"""A legacy chatroom's tools are named after their Apps.

The legacy assembly dials each App instance by its service id. The provider,
and so every tool the model sees, is still named after the App: the agent's
own code, a core-tool agent's four tools and the histories of older chats all
say shell__run_command.
"""

import hashlib

import pytest

from pantheon.agent_core_tools import CORE_TOOLS
from pantheon.factory import create_agent
from pantheonos.appkit.proxy import ToolsetProxy
from pantheonos.toolset import ToolSet, tool


class Shell(ToolSet):
    def __init__(self):
        super().__init__(name="shell")

    @tool
    async def run_command(self, command: str) -> str:
        """Run a command.

        Args:
            command: The command line.
        """
        return command


class Files(ToolSet):
    def __init__(self):
        super().__init__(name="file_manager")

    @tool
    async def read_file(self, file_path: str) -> str:
        """Read a file.

        Args:
            file_path: The file.
        """
        return file_path

    @tool
    async def write_file(self, file_path: str, content: str) -> str:
        """Write a file.

        Args:
            file_path: The file.
            content: Its text.
        """
        return file_path

    @tool
    async def update_file(self, file_path: str, content: str) -> str:
        """Change a file.

        Args:
            file_path: The file.
            content: The new text.
        """
        return file_path

    @tool
    async def glob(self, pattern: str) -> str:
        """Find files.

        Args:
            pattern: The pattern.
        """
        return pattern


class Service:
    def __init__(self, toolset):
        self.toolset = toolset

    async def invoke(self, method, args):
        if method == "list_tools":
            return await self.toolset.list_tools()
        return await getattr(self.toolset, method)(**args)


@pytest.fixture
def instances(monkeypatch):
    """Each App as the resolver hands it over: a proxy known by service id only."""
    toolsets = {"shell": Shell(), "file_manager": Files()}

    async def resolve(name):
        if name not in toolsets:
            raise RuntimeError(f"'{name}' is not a known App in the catalog")
        service_id = hashlib.sha256(f"legacy-names-{name}".encode()).hexdigest()
        proxy = ToolsetProxy.from_toolset(service_id)
        proxy.service = Service(toolsets[name])
        assert proxy.toolset_name == service_id
        return proxy

    monkeypatch.setattr("pantheon.factory._resolve_toolset_proxy", resolve)


def names(tools):
    return sorted(t["function"]["name"] for t in tools if "__" in t["function"]["name"])


CONFIG = dict(name="Leader", instructions="Test", model="gpt-4o-mini", icon="x", enable_mcp=False)


@pytest.mark.asyncio
async def test_toolsets_named_in_a_template_keep_their_app_names(instances):
    agent = await create_agent(**CONFIG, toolsets=["file_manager", "shell"])
    assert list(agent.providers) == ["file_manager", "shell"]
    assert names(await agent.get_tools_for_llm()) == [
        "file_manager__glob", "file_manager__read_file", "file_manager__update_file",
        "file_manager__write_file", "shell__run_command"]
    assert await agent.call_tool("shell__run_command", {"command": "echo ok"}) == "echo ok"


@pytest.mark.asyncio
async def test_a_core_tool_agent_keeps_its_four_tools(instances):
    # An agent that selects Apps (the factory's default team) in a legacy
    # chatroom: with providers named after service ids none of its core tools
    # matched, and it was given no tools at all.
    agent = await create_agent(**CONFIG, apps={})
    agent.enable_core_tools()
    assert names(await agent.get_tools_for_llm()) == sorted(CORE_TOOLS)


# ---- the team a legacy chatroom starts a new chat with ----

@pytest.fixture
def manager(tmp_path, monkeypatch):
    from pantheon.factory.template_io import FileBasedTemplateManager

    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def make(legacy: bool):
        if legacy:
            monkeypatch.setenv("PANTHEON_APPS_RUNNER", "local")
        else:
            monkeypatch.delenv("PANTHEON_APPS_RUNNER", raising=False)
        work = tmp_path / ("legacy" if legacy else "app")
        work.mkdir(exist_ok=True)
        return FileBasedTemplateManager(work_dir=work)
    return make


def test_a_legacy_chatroom_starts_chats_with_the_team_that_calls_tools_directly(manager):
    # The factory's default team is a core-tool agent that works through the
    # pantheon command; a legacy chatroom has no command gateway to answer it.
    team = manager(legacy=True).read_team("default")
    assert team.mode == "team"
    leader = team.agents[0]
    assert {"file_manager", "shell", "integrated_notebook", "web"} <= set(leader.toolsets)
    assert leader.app_selection() is None  # its toolsets are bound, every tool declared
    text = "\n".join(a.instructions or "" for a in team.agents)
    assert "pantheon apps" not in text and "pantheon agent run" not in text
    # No toolset this runtime cannot bind.
    assert not {"package", "code"} & {t for a in team.agents for t in a.toolsets or []}
    listed = {t.id: t for t in manager(legacy=True).list_teams()}
    assert listed["default"].mode == "team" and listed["default"].scope == "factory"
    assert "single_cell_team" in listed  # everything else still comes from the factory


def test_elsewhere_the_factory_default_team_is_unchanged(manager):
    team = manager(legacy=False).read_team("default")
    assert team.mode == "agent"
    assert {t.id: t for t in manager(legacy=False).list_teams()}["default"].mode == "agent"


def test_a_users_own_default_team_still_wins_in_a_legacy_chatroom(manager):
    m = manager(legacy=True)
    m.teams_dir.mkdir(parents=True, exist_ok=True)
    (m.teams_dir / "default.md").write_text(
        "---\nid: default\nname: Mine\ntype: team\nversion: 9.9.9\nagents:\n  - leader\n"
        "leader:\n  id: leader\n  name: Leader\n  model: normal\n  toolsets:\n    - shell\n---\n\nMine.\n")
    assert m.read_team("default").name == "Mine"


def test_a_chat_that_stored_the_core_tool_team_runs_the_legacy_team(manager):
    from pantheon.factory.template_io import legacy_chatroom_team

    stored = manager(legacy=False).read_team("default")      # what such a chat holds
    assert stored.mode == "agent"
    legacy = manager(legacy=True)
    replacement = legacy_chatroom_team(stored, legacy.read_team)
    assert replacement is not None and replacement.mode == "team" and replacement.id == "default"
    # A team that calls its tools directly is left alone, and so is every team outside a legacy chatroom.
    assert legacy_chatroom_team(replacement, legacy.read_team) is None
    app = manager(legacy=False)
    assert legacy_chatroom_team(stored, app.read_team) is None


# ---- a Hub's sandboxes copy the factory templates to the volume (global mode) ----

@pytest.fixture
def volume(tmp_path, monkeypatch):
    """One user's volume, booted as often as the test likes, in either mode."""
    from pantheon.factory.template_manager import TemplateManager

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PANTHEON_FACTORY_TEMPLATE_MODE", "global")
    monkeypatch.setattr(TemplateManager, "_image_factory_fingerprint", staticmethod(lambda: "image-1"))
    work = tmp_path / "workspace"
    work.mkdir()

    def boot(legacy: bool):
        if legacy:
            monkeypatch.setenv("PANTHEON_APPS_RUNNER", "local")
        else:
            monkeypatch.delenv("PANTHEON_APPS_RUNNER", raising=False)
        return TemplateManager(work_dir=work)
    return boot


def test_a_volume_synced_by_an_agent_app_image_gets_the_legacy_team_in_a_legacy_chatroom(volume):
    # Prod, 2026-11-28: the new image copied the core-tool default team to
    # every volume it started on, and that copy outranks the packaged files.
    first = volume(legacy=False)
    copy = first.settings.global_teams_dir / "default.md"
    assert "mode: agent" in copy.read_text()

    manager = volume(legacy=True)          # the same image, Agent App mode off
    assert "mode: agent" not in copy.read_text()
    assert manager.get_template("default").mode == "team"
    researcher = (manager.settings.global_agents_dir / "researcher.md").read_text()
    assert "pantheon apps" not in researcher and "toolsets:" in researcher
    # Everything without a legacy file is the factory's.
    assert (manager.settings.global_teams_dir / "single_cell_team.md").exists()

    again = volume(legacy=False)           # the Hub turns Agent App mode on for this user
    assert again.get_template("default").mode == "agent"


def test_a_team_the_user_changed_is_kept(volume):
    first = volume(legacy=False)
    copy = first.settings.global_teams_dir / "default.md"
    copy.write_text(copy.read_text().replace("name: General Team", "name: My Team"))
    assert volume(legacy=True).get_template("default").name == "My Team"
