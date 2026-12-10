"""Origin separation and materialization of platform and workspace skills."""

import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import meteorjson as orjson
import pytest
from pydantic import ValidationError

from tracecat.agent.executor import activity as activity_module
from tracecat.agent.executor.activity import SandboxedAgentExecutor
from tracecat.agent.skill.builtin import PLATFORM_SKILLS, staging
from tracecat.agent.skill.builtin.staging import (
    cached_platform_skill_plugin,
    stage_platform_skill_plugin,
)
from tracecat.agent.skill.frontmatter import parse_skill_markdown
from tracecat.agent.skill.schemas import SkillReadMinimal
from tracecat.agent.skill.types import ResolvedSkillRef, SkillOrigin
from tracecat.agent.types import AgentConfig
from tracecat.agent.workflow_config import (
    agent_config_from_payload,
    agent_config_to_payload,
)
from tracecat.agent.workflow_schemas import ResolvedSkillRefPayload


def test_platform_plugin_preserves_portable_names_and_qualifies_references(
    tmp_path: Path,
) -> None:
    vendored = tmp_path / "vendored"
    source = vendored / "tracecat-workspace-chat"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text(
        "---\nname: tracecat-workspace-chat\ndescription: Platform guidance\n---\n"
        "Follow `$tracecat-automation-best-practices`."
    )
    references = source / "references"
    references.mkdir()
    (references / "guide.md").write_text("Read `tracecat-slackbot-best-practices`.")
    # These are deliberately outside the skill. The host must not import plugin
    # capabilities other than its selected skill directories.
    (vendored / "hooks.json").write_text("{}")
    (vendored / ".mcp.json").write_text("{}")
    plugin = tmp_path / "plugin"

    stage_platform_skill_plugin(
        asset_names=["tracecat-workspace-chat"],
        vendored_root=vendored,
        plugin_root=plugin,
    )

    assert orjson.loads((plugin / ".claude-plugin" / "plugin.json").read_bytes()) == {
        "name": "tracecat"
    }
    staged = plugin / "skills" / "workspace-chat"
    markdown = (staged / "SKILL.md").read_text()
    parsed = parse_skill_markdown(markdown)
    assert parsed is not None
    assert parsed.name == staged.name == "workspace-chat"
    assert parsed.description == "Platform guidance"
    assert "$tracecat:automation-best-practices" in markdown
    assert (
        "`tracecat:slackbot-best-practices`"
        in (staged / "references" / "guide.md").read_text()
    )
    assert not (plugin / "hooks.json").exists()
    assert not (plugin / ".mcp.json").exists()
    assert not (plugin / "skills" / "automation-best-practices").exists()


@pytest.mark.anyio
async def test_workspace_skill_with_same_name_is_staged_independently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform = PLATFORM_SKILLS[0]
    vendored = tmp_path / "vendored"
    source = vendored / platform.asset_name
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text(
        f"---\nname: {platform.asset_name}\n---\nPlatform instructions"
    )
    plugin = tmp_path / "platform-plugin"
    stage_platform_skill_plugin(
        asset_names=[platform.asset_name], vendored_root=vendored, plugin_root=plugin
    )
    cached = tmp_path / "cache"
    cached.mkdir()
    workspace_markdown = (
        f"---\nname: {platform.skill_name}\n---\nWorkspace instructions"
    )
    (cached / "SKILL.md").write_text(workspace_markdown)
    resolved = ResolvedSkillRef(
        skill_id=uuid.uuid4(),
        skill_name=platform.skill_name,
        skill_version_id=uuid.uuid4(),
        manifest_sha256="a" * 64,
    )

    @asynccontextmanager
    async def with_session(*, role: object):
        del role
        yield SimpleNamespace(
            get_versions_file_materializations=AsyncMock(return_value={})
        )

    monkeypatch.setattr(
        activity_module,
        "TRACECAT__AGENT_SKILL_CACHE_DIR",
        str(tmp_path / "skill-cache"),
    )
    monkeypatch.setattr(activity_module.SkillService, "with_session", with_session)
    materialize = AsyncMock(return_value=cached)
    executor = SimpleNamespace(
        input=SimpleNamespace(
            config=SimpleNamespace(resolved_skills=[resolved]), role=object()
        ),
        _ensure_cached_skill_dir=materialize,
    )
    workspace_skills = tmp_path / "workspace-skills"
    workspace_skills.mkdir()
    stage = SandboxedAgentExecutor._stage_resolved_skills.__get__(executor)
    await stage(workspace_skills)  # ty: ignore[invalid-argument-type]

    assert resolved.origin is SkillOrigin.WORKSPACE
    assert platform.origin is SkillOrigin.PLATFORM
    assert (
        workspace_skills / platform.skill_name / "SKILL.md"
    ).read_text() == workspace_markdown
    assert (
        "Platform instructions"
        in (plugin / "skills" / platform.skill_name / "SKILL.md").read_text()
    )
    materialize.assert_awaited_once()


def _vendor_platform_skills(root: Path) -> Path:
    for skill in PLATFORM_SKILLS:
        source = root / skill.asset_name
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text(
            f"---\nname: {skill.asset_name}\n---\n{skill.asset_name} guidance"
        )
    return root


class TestCachedPlatformSkillPlugin:
    """Each platform skill set is staged once per process and then reused."""

    @pytest.fixture(autouse=True)
    def empty_process_cache(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(staging, "_staged_plugins", {})

    def test_same_skill_set_reuses_one_staged_plugin(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        vendored = _vendor_platform_skills(tmp_path / "vendored")
        cache_root = tmp_path / "cache"
        stages: list[tuple[str, ...]] = []
        stage = staging.stage_platform_skill_plugin

        def counting_stage(*, asset_names, vendored_root, plugin_root) -> None:  # noqa: ANN001
            stages.append(tuple(asset_names))
            stage(
                asset_names=asset_names,
                vendored_root=vendored_root,
                plugin_root=plugin_root,
            )

        monkeypatch.setattr(staging, "stage_platform_skill_plugin", counting_stage)
        first, second = PLATFORM_SKILLS[0].asset_name, PLATFORM_SKILLS[1].asset_name

        plugin = cached_platform_skill_plugin(
            asset_names=[first, second], vendored_root=vendored, cache_root=cache_root
        )
        # Order, duplicates and unknown names don't change the skill set.
        again = cached_platform_skill_plugin(
            asset_names=[second, first, first, "tracecat-unknown"],
            vendored_root=vendored,
            cache_root=cache_root,
        )
        other = cached_platform_skill_plugin(
            asset_names=[first], vendored_root=vendored, cache_root=cache_root
        )

        assert plugin is not None and other is not None
        assert again == plugin
        assert other != plugin
        assert plugin.parent == other.parent == cache_root
        assert stages == [tuple(sorted([first, second])), (first,)]
        assert {path.name for path in (plugin / "skills").iterdir()} == {
            PLATFORM_SKILLS[0].skill_name,
            PLATFORM_SKILLS[1].skill_name,
        }
        assert {path.name for path in (other / "skills").iterdir()} == {
            PLATFORM_SKILLS[0].skill_name
        }

    def test_restages_when_the_staged_plugin_is_gone(self, tmp_path: Path) -> None:
        vendored = _vendor_platform_skills(tmp_path / "vendored")
        names = [PLATFORM_SKILLS[0].asset_name]
        plugin = cached_platform_skill_plugin(
            asset_names=names, vendored_root=vendored, cache_root=tmp_path / "cache"
        )
        assert plugin is not None
        (plugin / ".claude-plugin" / "plugin.json").unlink()

        restaged = cached_platform_skill_plugin(
            asset_names=names, vendored_root=vendored, cache_root=tmp_path / "cache"
        )

        assert restaged is not None
        assert restaged != plugin
        assert (restaged / ".claude-plugin" / "plugin.json").is_file()

    def test_failed_staging_is_not_cached(self, tmp_path: Path) -> None:
        cache_root = tmp_path / "cache"
        names = [PLATFORM_SKILLS[0].asset_name]
        with pytest.raises(FileNotFoundError):
            cached_platform_skill_plugin(
                asset_names=names,
                vendored_root=tmp_path / "missing",
                cache_root=cache_root,
            )
        assert list(cache_root.iterdir()) == []
        assert staging._staged_plugins == {}

        vendored = _vendor_platform_skills(tmp_path / "vendored")
        plugin = cached_platform_skill_plugin(
            asset_names=names, vendored_root=vendored, cache_root=cache_root
        )
        assert plugin is not None

    def test_no_catalog_skills_returns_none(self, tmp_path: Path) -> None:
        assert (
            cached_platform_skill_plugin(
                asset_names=["tracecat-unknown"],
                vendored_root=tmp_path,
                cache_root=tmp_path / "cache",
            )
            is None
        )
        assert not (tmp_path / "cache").exists()


def test_workspace_response_cannot_claim_platform_origin() -> None:
    with pytest.raises(ValidationError) as exc:
        SkillReadMinimal.model_validate({"origin": "platform"})
    assert any(error["loc"] == ("origin",) for error in exc.value.errors())


def test_prefixed_workspace_frontmatter_is_valid() -> None:
    parsed = parse_skill_markdown(
        "---\nname: tracecat-triage\n---\nWorkspace instructions"
    )
    assert parsed is not None
    assert parsed.name == "tracecat-triage"


def test_workspace_origin_survives_workflow_serialization() -> None:
    skill = ResolvedSkillRef(
        skill_id=uuid.uuid4(),
        skill_name="tracecat-triage",
        skill_version_id=uuid.uuid4(),
        manifest_sha256="a" * 64,
    )
    config = AgentConfig(
        model_name="synthetic", model_provider="anthropic", resolved_skills=[skill]
    )
    payload = agent_config_to_payload(config)
    assert payload.resolved_skills is not None
    assert payload.resolved_skills[0].model_dump(mode="json")["origin"] == "workspace"
    assert agent_config_from_payload(payload).resolved_skills == [skill]
    with pytest.raises(ValidationError):
        ResolvedSkillRefPayload.model_validate(
            {**payload.resolved_skills[0].model_dump(), "origin": "platform"}
        )
