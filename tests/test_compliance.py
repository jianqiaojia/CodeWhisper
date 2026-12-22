"""Unit tests for CodeWhisper V2 SFI default-deny workspace compliance guard."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from codewhisper.config import ComplianceSettings, evaluate_workspace_compliance
from codewhisper.models import SpeechProviderKind


def test_default_deny_blocks_when_allowlist_empty(tmp_path: Path) -> None:
    workspace = tmp_path / "personal_project"
    workspace.mkdir()

    compliance = ComplianceSettings(
        personal_azure_allowed_paths=[],
        corp_blocked_paths=[],
    )
    decision = evaluate_workspace_compliance(str(workspace), compliance)

    assert decision.allowed_personal_azure is False
    assert decision.provider == SpeechProviderKind.LOCAL_FALLBACK
    assert "default-deny" in decision.reason.lower()


def test_empty_cwd_is_blocked() -> None:
    compliance = ComplianceSettings(personal_azure_allowed_paths=["Q:\\Personal"])
    decision = evaluate_workspace_compliance("   ", compliance)

    assert decision.allowed_personal_azure is False
    assert decision.provider == SpeechProviderKind.LOCAL_FALLBACK


def test_allowed_path_permits_personal_azure(tmp_path: Path) -> None:
    allowed_root = tmp_path / "PersonalLab"
    child = allowed_root / "codewhisper"
    child.mkdir(parents=True)

    compliance = ComplianceSettings(
        personal_azure_allowed_paths=[str(allowed_root)],
        corp_blocked_paths=[],
    )
    decision = evaluate_workspace_compliance(str(child), compliance)

    assert decision.allowed_personal_azure is True
    assert decision.provider == SpeechProviderKind.AZURE_PERSONAL_F0
    assert decision.canonical_cwd


def test_corp_blocked_path_overrides_allowed_parent(tmp_path: Path) -> None:
    parent = tmp_path / "WorkDrive"
    corp_repo = parent / "Edge" / "src"
    corp_repo.mkdir(parents=True)

    compliance = ComplianceSettings(
        personal_azure_allowed_paths=[str(parent)],
        corp_blocked_paths=[str(parent / "Edge")],
    )
    decision = evaluate_workspace_compliance(str(corp_repo), compliance)

    assert decision.allowed_personal_azure is False
    assert decision.provider == SpeechProviderKind.LOCAL_FALLBACK
    assert "blocked corporate path" in decision.reason.lower()


def test_case_insensitive_path_matching(tmp_path: Path) -> None:
    allowed_root = tmp_path / "MyPersonalDir"
    sub = allowed_root / "SubProject"
    sub.mkdir(parents=True)

    # Swap casing on both allowlist and denylist checks on Windows (case-insensitive fs).
    compliance_allow = ComplianceSettings(
        personal_azure_allowed_paths=[str(allowed_root).upper()],
        corp_blocked_paths=[],
    )
    decision_allow = evaluate_workspace_compliance(str(sub).lower(), compliance_allow)
    if os.name == "nt":
        assert decision_allow.allowed_personal_azure is True
        assert decision_allow.provider == SpeechProviderKind.AZURE_PERSONAL_F0

    compliance_block = ComplianceSettings(
        personal_azure_allowed_paths=[str(allowed_root).upper()],
        corp_blocked_paths=[str(sub).upper()],
    )
    decision_block = evaluate_workspace_compliance(str(sub).lower(), compliance_block)
    if os.name == "nt":
        assert decision_block.allowed_personal_azure is False
        assert decision_block.provider == SpeechProviderKind.LOCAL_FALLBACK


def test_symlink_or_junction_canonicalization_blocks_escaped_corp_path(tmp_path: Path) -> None:
    corp_target = tmp_path / "CorpSecretRepo"
    corp_target.mkdir()
    allowed_root = tmp_path / "PersonalAllowed"
    allowed_root.mkdir()
    link_path = allowed_root / "sneaky_link"

    created = False
    try:
        os.symlink(corp_target, link_path, target_is_directory=True)
        created = True
    except OSError:
        if os.name == "nt":
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_path), str(corp_target)],
                capture_output=True,
                text=True,
                check=False,
            )
            created = proc.returncode == 0 and link_path.exists()

    if not created:
        pytest.skip("Unable to create symlink or NTFS junction in this environment")

    compliance = ComplianceSettings(
        personal_azure_allowed_paths=[str(allowed_root)],
        corp_blocked_paths=[str(corp_target)],
    )
    decision = evaluate_workspace_compliance(str(link_path), compliance)

    assert decision.allowed_personal_azure is False
    assert decision.provider == SpeechProviderKind.LOCAL_FALLBACK
    assert "blocked corporate path" in decision.reason.lower()


@pytest.mark.parametrize(
    "remote_url",
    [
        "https://dev.azure.com/microsoft/Edge/_git/chromium.src",
        "https://msazure.visualstudio.com/One/_git/Service",
        "https://dev.azure.com/mseng/Domino/_git/Build",
        "https://microsoft.visualstudio.com/OS/_git/os.2020",
    ],
)
def test_corporate_git_remote_blocks_even_inside_allowed_path(
    tmp_path: Path,
    remote_url: str,
) -> None:
    allowed_root = tmp_path / "AllowedRoot"
    repo_root = allowed_root / "repo"
    nested = repo_root / "src" / "pkg"
    nested.mkdir(parents=True)
    git_dir = repo_root / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text(
        f'[remote "origin"]\n\turl = {remote_url}\n',
        encoding="utf-8",
    )

    compliance = ComplianceSettings(
        personal_azure_allowed_paths=[str(allowed_root)],
        corp_blocked_paths=[],
        block_corporate_git_remotes=True,
    )
    decision = evaluate_workspace_compliance(str(nested), compliance)

    assert decision.allowed_personal_azure is False
    assert decision.provider == SpeechProviderKind.LOCAL_FALLBACK
    assert "corporate git remote" in decision.reason.lower()


def test_personal_github_remote_inside_allowed_path_is_permitted(tmp_path: Path) -> None:
    allowed_root = tmp_path / "AllowedRoot"
    repo_root = allowed_root / "my_side_project"
    repo_root.mkdir(parents=True)
    git_dir = repo_root / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text(
        '[remote "origin"]\n\turl = https://github.com/example-user/codewhisper.git\n',
        encoding="utf-8",
    )

    compliance = ComplianceSettings(
        personal_azure_allowed_paths=[str(allowed_root)],
        corp_blocked_paths=[],
        block_corporate_git_remotes=True,
    )
    decision = evaluate_workspace_compliance(str(repo_root), compliance)

    assert decision.allowed_personal_azure is True
    assert decision.provider == SpeechProviderKind.AZURE_PERSONAL_F0


def test_git_worktree_pointer_corporate_remote_is_detected(tmp_path: Path) -> None:
    allowed_root = tmp_path / "AllowedRoot"
    main_git = tmp_path / "main_repo" / ".git"
    wt_git_meta = main_git / "worktrees" / "wt1"
    wt_git_meta.mkdir(parents=True)
    (main_git / "config").write_text(
        '[remote "origin"]\n\turl = https://dev.azure.com/microsoft/Edge/_git/edge\n',
        encoding="utf-8",
    )

    wt_dir = allowed_root / "wt1"
    wt_dir.mkdir(parents=True)
    (wt_dir / ".git").write_text(f"gitdir: {wt_git_meta}\n", encoding="utf-8")

    compliance = ComplianceSettings(
        personal_azure_allowed_paths=[str(allowed_root)],
        corp_blocked_paths=[],
        block_corporate_git_remotes=True,
    )
    decision = evaluate_workspace_compliance(str(wt_dir), compliance)

    assert decision.allowed_personal_azure is False
    assert decision.provider == SpeechProviderKind.LOCAL_FALLBACK
    assert "corporate git remote" in decision.reason.lower()


@pytest.mark.parametrize(
    "remote_url",
    [
        "git@ssh.dev.azure.com:v3/microsoft/Repo/proj",
        "ssh://user@ssh.dev.azure.com/v3/msazure/Org/Repo",
        "git@ssh.dev.azure.com:v3/mseng/Domino/Build",
    ],
)
def test_ssh_azure_devops_corporate_remote_blocks(tmp_path: Path, remote_url: str) -> None:
    allowed_root = tmp_path / "AllowedRoot"
    repo_root = allowed_root / "ssh_corp_repo"
    sub = repo_root / "src"
    sub.mkdir(parents=True)
    git_dir = repo_root / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text(
        f'[remote "origin"]\n\turl = {remote_url}\n',
        encoding="utf-8",
    )

    compliance = ComplianceSettings(
        personal_azure_allowed_paths=[str(allowed_root)],
        corp_blocked_paths=[],
        block_corporate_git_remotes=True,
    )
    decision = evaluate_workspace_compliance(str(sub), compliance)

    assert decision.allowed_personal_azure is False
    assert decision.provider == SpeechProviderKind.LOCAL_FALLBACK
    assert "corporate git remote" in decision.reason.lower()


def test_deeply_nested_directory_inside_corporate_repo_is_still_blocked(tmp_path: Path) -> None:
    allowed_root = tmp_path / "AllowedRoot"
    repo_root = allowed_root / "deep_corp"
    git_dir = repo_root / ".git"
    git_dir.mkdir(parents=True)
    (git_dir / "config").write_text(
        '[remote "origin"]\n\turl = https://dev.azure.com/microsoft/Proj/_git/repo\n',
        encoding="utf-8",
    )

    deep_dir = repo_root
    for idx in range(18):
        deep_dir = deep_dir / f"d{idx}"
    deep_dir.mkdir(parents=True)

    compliance = ComplianceSettings(
        personal_azure_allowed_paths=[str(allowed_root)],
        corp_blocked_paths=[],
        block_corporate_git_remotes=True,
    )
    decision = evaluate_workspace_compliance(str(deep_dir), compliance)

    assert decision.allowed_personal_azure is False
    assert decision.provider == SpeechProviderKind.LOCAL_FALLBACK
    assert "corporate git remote" in decision.reason.lower()


def test_nested_personal_git_inside_outer_corporate_repo_is_still_blocked(tmp_path: Path) -> None:
    allowed_root = tmp_path / "AllowedRoot"
    outer_corp = allowed_root / "outer_corp"
    (outer_corp / ".git").mkdir(parents=True)
    (outer_corp / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = git@ssh.dev.azure.com:v3/microsoft/Outer/Repo\n',
        encoding="utf-8",
    )

    inner_personal = outer_corp / "third_party" / "personal_subrepo"
    (inner_personal / ".git").mkdir(parents=True)
    (inner_personal / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://github.com/example-user/helper.git\n',
        encoding="utf-8",
    )
    work_dir = inner_personal / "pkg"
    work_dir.mkdir()

    compliance = ComplianceSettings(
        personal_azure_allowed_paths=[str(allowed_root)],
        corp_blocked_paths=[],
        block_corporate_git_remotes=True,
    )
    decision = evaluate_workspace_compliance(str(work_dir), compliance)

    assert decision.allowed_personal_azure is False
    assert decision.provider == SpeechProviderKind.LOCAL_FALLBACK
    assert "corporate git remote" in decision.reason.lower()


def test_default_compliance_settings_has_empty_corp_blocked_paths() -> None:
    defaults = ComplianceSettings()
    assert defaults.corp_blocked_paths == []
    assert defaults.personal_azure_allowed_paths == []
    assert defaults.block_corporate_git_remotes is True
