"""Unit tests confirming all workspaces allow Azure Speech with zero directory restrictions."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from codewhisper.config import (
    CodeWhisperConfig,
    ComplianceSettings,
    evaluate_workspace_compliance,
    load_config,
)
from codewhisper.models import SpeechProviderKind


def test_any_workspace_allows_azure_speech(tmp_path: Path) -> None:
    workspace = tmp_path / "any_project"
    workspace.mkdir()

    decision = evaluate_workspace_compliance(str(workspace))

    assert decision.allowed_personal_azure is True
    assert decision.provider == SpeechProviderKind.AZURE_PERSONAL_F0
    assert "all workspaces allowed" in decision.reason.lower()
    assert decision.canonical_cwd


def test_empty_or_whitespace_cwd_allows_azure_speech() -> None:
    for raw in ("", "   "):
        decision = evaluate_workspace_compliance(raw, ComplianceSettings())
        assert decision.allowed_personal_azure is True
        assert decision.provider == SpeechProviderKind.AZURE_PERSONAL_F0
        assert decision.canonical_cwd == ""


@pytest.mark.parametrize(
    "remote_url",
    [
        "https://dev.azure.com/example-org/Project/_git/repo",
        "https://example-org.visualstudio.com/One/_git/Service",
        "git@ssh.dev.azure.com:v3/example-org/Repo/proj",
        "https://github.com/example-user/codewhisper.git",
    ],
)
def test_any_git_repo_remote_allows_azure_speech(tmp_path: Path, remote_url: str) -> None:
    repo_root = tmp_path / "repo"
    nested = repo_root / "src" / "pkg"
    nested.mkdir(parents=True)
    git_dir = repo_root / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text(
        f'[remote "origin"]\n\turl = {remote_url}\n',
        encoding="utf-8",
    )

    decision = evaluate_workspace_compliance(str(nested), ComplianceSettings())

    assert decision.allowed_personal_azure is True
    assert decision.provider == SpeechProviderKind.AZURE_PERSONAL_F0


def test_legacy_config_json_with_old_compliance_keys_loads_cleanly(tmp_path: Path) -> None:
    legacy_cfg = {
        "hub": {"port": 9123},
        "compliance": {
            "personal_azure_allowed_paths": [r"C:\Workspace\CodeWhisper"],
            "corp_blocked_paths": [r"C:\Workspace\PrivateRepo"],
            "block_corporate_git_remotes": True,
            "corp_remote_markers": ["dev.azure.com/example-org"],
        },
    }
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps(legacy_cfg), encoding="utf-8")

    loaded = load_config(cfg_file)
    assert loaded.hub.port == 9123
    assert isinstance(loaded.compliance, ComplianceSettings)

    # Even a previously blocked path is now allowed without restriction.
    decision = evaluate_workspace_compliance(r"C:\Workspace\PrivateRepo\src", loaded.compliance)
    assert decision.allowed_personal_azure is True
    assert decision.provider == SpeechProviderKind.AZURE_PERSONAL_F0


def test_config_example_json_validates_without_compliance_section() -> None:
    example_path = Path(__file__).resolve().parent.parent / "config.example.json"
    raw = json.loads(example_path.read_text(encoding="utf-8"))
    assert "compliance" not in raw

    cfg = CodeWhisperConfig.model_validate(raw)
    assert cfg.hub.port == 8765
    decision = evaluate_workspace_compliance(str(example_path.parent), cfg.compliance)
    assert decision.allowed_personal_azure is True
    assert decision.provider == SpeechProviderKind.AZURE_PERSONAL_F0
