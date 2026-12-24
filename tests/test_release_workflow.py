from pathlib import Path
import plistlib
import tomllib


REPO_ROOT = Path(__file__).resolve().parent.parent
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"
RELEASE_VERSION = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]["version"]
RELEASE_NOTES = REPO_ROOT / ".github" / "release-notes" / f"v{RELEASE_VERSION}.md"


def test_host_version_range_matches_contract_and_supported_releases():
    import json

    from packaging.specifiers import SpecifierSet
    import yaml

    manifest = yaml.safe_load((REPO_ROOT / "plugin.yaml").read_text())
    contract = json.loads((REPO_ROOT / "dependency-contract.json").read_text())
    allowed = SpecifierSet(manifest["requires_hermes"])
    assert allowed == SpecifierSet(contract["supported_versions"]["hermes_agent"])
    assert all(version in allowed for version in ("0.23.4", "0.23.6", "1.0.0", "1.0.8", "1.1.0", "1.1.99"))
    assert all(version not in allowed for version in ("0.23.3", "1.2.0", "2.0.0"))


def test_release_workflow_requires_curated_tag_specific_notes():
    workflow = RELEASE_WORKFLOW.read_text(encoding="utf-8")

    assert 'NOTES_FILE=".github/release-notes/${GITHUB_REF_NAME}.md"' in workflow
    assert 'body_path: .github/release-notes/${{ github.ref_name }}.md' in workflow
    assert "generate_release_notes: false" in workflow
    assert "git log --pretty" not in workflow


def test_release_workflow_marks_rc_tags_as_prereleases_not_latest():
    workflow = RELEASE_WORKFLOW.read_text(encoding="utf-8")

    assert "prerelease: ${{ contains(github.ref_name, '-') }}" in workflow
    assert "make_latest: ${{ contains(github.ref_name, '-') && 'false' || 'true' }}" in workflow
    assert "draft: false" in workflow


def test_release_identity_surfaces_are_synchronized():
    import yaml

    from hermes_lcm.memory_tools import StdioServer

    manifest = yaml.safe_load((REPO_ROOT / "plugin.yaml").read_text(encoding="utf-8"))
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text())
    bundle = plistlib.loads((REPO_ROOT / "macOS" / "Info.plist").read_bytes())
    reply = StdioServer(None).reply({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    operator_guide = (REPO_ROOT / "docs" / "operator-guide.md").read_text(
        encoding="utf-8"
    )
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    bug_report = (
        REPO_ROOT / ".github" / "ISSUE_TEMPLATE" / "bug_report.yml"
    ).read_text(encoding="utf-8")

    assert manifest["version"] == RELEASE_VERSION
    assert [p["version"] for p in lock["package"] if p["name"] == "mnemonikon"] == [RELEASE_VERSION]
    assert bundle["CFBundleShortVersionString"] == RELEASE_VERSION
    assert reply["result"]["serverInfo"]["version"] == RELEASE_VERSION
    assert f"releases/tag/v{RELEASE_VERSION}" in readme
    assert f"git clone --branch v{RELEASE_VERSION} " in readme
    packaging = (REPO_ROOT / "docs" / "packaging.md").read_text(encoding="utf-8")
    assert "hermes plugins install ben-wf/mnemonikon --enable" in readme.splitlines()
    assert f"refs/tags/v{RELEASE_VERSION}^{{}}" in packaging
    assert f"/archive/refs/tags/v{RELEASE_VERSION}.zip" in readme
    assert f"/tree/v{RELEASE_VERSION}" in packaging
    assert f"mnemonikon-{RELEASE_VERSION}" in readme
    assert f"mnemonikon v{RELEASE_VERSION} (15 tools)" in readme
    assert f"mnemonikon v{RELEASE_VERSION} (15 tools)" in operator_guide
    assert f"## v{RELEASE_VERSION} - " in changelog
    assert f"v{RELEASE_VERSION}, main, or commit SHA" in bug_report


def test_upgrade_guide_requires_sqlite_safe_backup_semantics():
    operator_guide = " ".join(
        (REPO_ROOT / "docs" / "operator-guide.md")
        .read_text(encoding="utf-8")
        .split()
    )

    assert "the only supported online backup path" in operator_guide
    assert "stop Hermes and every other process that can write the database" in operator_guide
    assert "`lcm.db-wal` and `lcm.db-shm`" in operator_guide
    assert "one quiescent snapshot" in operator_guide


def test_upgrade_guide_covers_stable_and_prerelease_paths():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    operator_guide = " ".join(
        (REPO_ROOT / "docs" / "operator-guide.md")
        .read_text(encoding="utf-8")
        .split()
    )

    assert "## Upgrade from v0.20.0 or v0.21.0-rc2 to v1.0.0-rc.1" in operator_guide
    assert (
        "A database created by either v0.20.0 or v0.21.0-rc2 opens in place"
        in operator_guide
    )
    assert (
        "For rollback to either v0.20.0 or v0.21.0-rc2, restore the pre-upgrade "
        "backup" in operator_guide
    )
    assert (
        "docs/operator-guide.md#upgrade-from-v0200-or-v0210-rc2-to-v100-rc1"
        in readme
    )


def test_preanswer_guide_discloses_inherited_embedding_provider_behavior():
    operator_guide = " ".join(
        (REPO_ROOT / "docs" / "operator-guide.md")
        .read_text(encoding="utf-8")
        .split()
    )

    assert "may call `lcm_recall`" in operator_guide
    assert "may send the current question to that provider" in operator_guide
    assert "Disabling the selective compiler does not prevent" in operator_guide
    assert "Pre-answer evidence alone remains provider-free." not in operator_guide


def test_release_notes_identify_mnemonikon_and_its_ledger_origin():
    notes = RELEASE_NOTES.read_text(encoding="utf-8")

    assert notes.startswith(f"# Mnemonikon v{RELEASE_VERSION}\n")
    assert f"/blob/v{RELEASE_VERSION}/README.md" in notes
    assert "#589" in notes
    assert "lcm.db" in notes
    assert "Stephen Schoettler" in notes
