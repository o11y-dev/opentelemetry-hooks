import re
import json
from contextlib import redirect_stderr
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
from pathlib import Path
from unittest.mock import Mock

import pytest


def _load_script(name: str):
    repo_root = Path(__file__).resolve().parent.parent
    module_path = repo_root / "scripts" / f"{name}.py"
    spec = spec_from_file_location(f"test_{name}_module", module_path)
    assert spec is not None and spec.loader is not None, f"Could not load spec for {module_path}"
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


release_workflow = _load_script("release_workflow")
bump_version = _load_script("bump_version")


def write_native_record(root, *, version="0.16.0", complete=True):
    path = root / "docs" / f"release-{version}-validation.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({
        "candidate_version": version,
        "release_ready": False,
        "publication_verification": {"merged": False, "published": False},
        "native_canaries": {
            "native_matrix_complete": complete,
            "runtime_source_sha256": release_workflow._native_runtime_fingerprint(root),
        },
    }))
    return path


def write_cursor_advisory_record(root, *, version="0.16.0"):
    path = write_native_record(root, version=version, complete=False)
    record = json.loads(path.read_text())
    record['native_canaries'].update({
        'advisory_adapters': ['cursor'],
        'adapters': [
            {'adapter': name, 'status': 'passed'}
            for name in ('claude', 'codex', 'copilot', 'gemini', 'opencode', 'antigravity')
        ] + [{'adapter': 'cursor', 'status': 'native_validation_incomplete'}],
    })
    path.write_text(json.dumps(record))
    return path


@pytest.fixture(autouse=True)
def native_candidate(tmp_path, monkeypatch):
    root = tmp_path / "candidate"
    root.mkdir()
    (root / "pyproject.toml").write_text('[project]\nversion = "0.16.0"\n')
    for name in ("otel_hook.py", "enrichment_connectors.py", "otel_hooks/__init__.py",
                 "otel_hooks/runtime/worker.py", "plugin/opencode.ts"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("// native fixture\n" if name.endswith(".ts") else "# native fixture\n")
    write_native_record(root)
    monkeypatch.setattr(release_workflow, "ROOT", root)
    return root


def test_parse_semantic_release_output_ignores_already_released_version():
    output = "\n".join([
        "[20:31:38] WARNING  Token value is missing!",
        "0.1.1",
        "No release will be made, 0.1.1 has already been released!",
    ])

    assert release_workflow.parse_semantic_release_output(output) is None


def test_determine_version_prefers_untagged_pyproject_version(tmp_path: Path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nversion = "0.2.0"\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(release_workflow, "version_tag_exists", lambda version, root=None: False)
    runner = Mock()
    version = release_workflow.determine_version(root=tmp_path, runner=runner)

    assert version == "0.2.0"
    runner.assert_not_called()


def test_determine_version_uses_semantic_release_when_tag_exists(tmp_path: Path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nversion = "0.1.1"\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(release_workflow, "version_tag_exists", lambda version, root: True)
    runner = Mock(return_value=Mock(stdout="0.2.0\n", stderr="", returncode=0))

    version = release_workflow.determine_version(root=tmp_path, force="minor", runner=runner)

    assert version == "0.2.0"
    runner.assert_called_once()
    assert runner.call_args.args[0] == ["semantic-release", "version", "--print", "--minor"]


def test_determine_version_skips_manual_version_when_tag_exists(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(release_workflow, "version_tag_exists", lambda version, root=None: True)
    runner = Mock()

    version = release_workflow.determine_version(
        manual_version="0.2.0",
        root=tmp_path,
        runner=runner,
    )

    assert version is None
    runner.assert_not_called()


def test_version_tag_exists_checks_tag_namespace_only(monkeypatch):
    run = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(release_workflow.subprocess, "run", run)

    assert release_workflow.version_tag_exists("0.2.0") is True
    assert run.call_args.args[0] == [
        "git",
        "show-ref",
        "--tags",
        "--verify",
        "--quiet",
        "refs/tags/v0.2.0",
    ]


def test_version_tag_exists_returns_false_when_tag_is_missing(monkeypatch):
    run = Mock(return_value=Mock(returncode=1))
    monkeypatch.setattr(release_workflow.subprocess, "run", run)

    assert release_workflow.version_tag_exists("0.2.0") is False


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        (None, "pyproject.toml not found"),
        ("not = [valid", "pyproject.toml is not valid TOML"),
        ("[project]\nname = 'opentelemetry-hooks'\n", "pyproject.toml missing [project].version"),
    ],
)
def test_read_project_version_reports_common_configuration_errors(
    tmp_path: Path, contents: str | None, message: str
):
    pyproject = tmp_path / "pyproject.toml"
    if contents is not None:
        pyproject.write_text(contents, encoding="utf-8")

    with pytest.raises(ValueError, match=re.escape(message)):
        release_workflow.read_project_version(pyproject)


def test_extract_release_notes_uses_requested_section_only(tmp_path: Path):
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        "\n".join([
            "# Changelog",
            "",
            "## 0.3.0 (unreleased)",
            "",
            "### Added",
            "- future work",
            "",
            "## 0.2.0 (2026-04-13)",
            "",
            "### Added",
            "- shipped change",
            "",
            "### Fixed",
            "- released fix",
            "",
        ]),
        encoding="utf-8",
    )

    notes = release_workflow.extract_release_notes("0.2.0", changelog)

    assert notes == "### Added\n- shipped change\n\n### Fixed\n- released fix\n"
    assert "future work" not in notes


def test_extract_release_notes_requires_existing_section(tmp_path: Path):
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# Changelog\n", encoding="utf-8")

    with pytest.raises(ValueError, match="no changelog section found for 0.2.0"):
        release_workflow.extract_release_notes("0.2.0", changelog)


def test_extract_release_notes_raises_on_empty_section(tmp_path: Path):
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        "\n".join([
            "# Changelog",
            "",
            "## 0.3.0 (2026-04-14)",
            "",
            "## 0.2.1 (2026-04-14)",
            "",
            "### Added",
            "- shipped change",
            "",
        ]),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="changelog section for 0.3.0 is empty"):
        release_workflow.extract_release_notes("0.3.0", changelog)


def test_stamp_changelog_updates_matching_unreleased_section(tmp_path: Path):
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        "\n".join([
            "# Changelog",
            "",
            "## 0.2.1 (unreleased)",
            "",
            "- shipped change",
            "",
        ]),
        encoding="utf-8",
    )

    bump_version.stamp_changelog("0.2.1", changelog, today="2026-04-14")

    assert "## 0.2.1 (2026-04-14)" in changelog.read_text(encoding="utf-8")


def test_stamp_changelog_promotes_first_unreleased_section_when_versions_differ(
    tmp_path: Path,
):
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        "\n".join([
            "# Changelog",
            "",
            "## 0.3.0 (unreleased)",
            "",
            "### Added",
            "- shipped change",
            "",
        ]),
        encoding="utf-8",
    )

    bump_version.stamp_changelog("0.2.1", changelog, today="2026-04-14")

    stamped = changelog.read_text(encoding="utf-8")
    assert "## 0.2.1 (2026-04-14)" in stamped
    assert "0.3.0 (unreleased)" not in stamped


def test_stamp_changelog_skips_when_already_stamped_and_has_content(tmp_path: Path):
    changelog = tmp_path / "CHANGELOG.md"
    original = "\n".join([
        "# Changelog",
        "",
        "## 0.3.1 (unreleased)",
        "",
        "## 0.3.0 (2026-04-14)",
        "",
        "### Added",
        "- a real change",
        "",
        "## 0.2.1 (2026-04-14)",
        "",
        "### Added",
        "- older change",
        "",
    ])
    changelog.write_text(original, encoding="utf-8")

    bump_version.stamp_changelog("0.3.0", changelog, today="2026-04-14")

    result = changelog.read_text(encoding="utf-8")
    assert result == original
    assert result.count("## 0.3.0") == 1


def test_stamp_changelog_rejects_empty_section(tmp_path: Path):
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        "\n".join([
            "# Changelog",
            "",
            "## 0.3.0 (unreleased)",
            "",
            "## 0.2.1 (2026-04-14)",
            "",
            "### Added",
            "- shipped change",
            "",
        ]),
        encoding="utf-8",
    )

    with pytest.raises(SystemExit):
        bump_version.stamp_changelog("0.3.0", changelog, today="2026-04-14")


def test_stamp_changelog_succeeds_with_content(tmp_path: Path):
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        "\n".join([
            "# Changelog",
            "",
            "## 0.3.0 (unreleased)",
            "",
            "### Added",
            "- a real change",
            "",
            "## 0.2.1 (2026-04-14)",
            "",
        ]),
        encoding="utf-8",
    )

    bump_version.stamp_changelog("0.3.0", changelog, today="2026-04-14")
    assert "## 0.3.0 (2026-04-14)" in changelog.read_text(encoding="utf-8")


def test_stamp_changelog_warning_mentions_actual_path(tmp_path: Path):
    changelog = tmp_path / "nested" / "CHANGELOG.md"
    changelog.parent.mkdir()
    changelog.write_text("# Changelog\n", encoding="utf-8")
    stderr = StringIO()

    with redirect_stderr(stderr):
        bump_version.stamp_changelog("0.2.1", changelog, today="2026-04-14")

    assert str(changelog) in stderr.getvalue()


RELEASE_SHA = 'a' * 40
RELEASE_REPO = 'example/hooks'


def release_api(*, jobs=None, runs=None, branch='main', latest_sha=RELEASE_SHA):
    if jobs is None:
        jobs = [{'name': name, 'status': 'completed', 'conclusion': 'success'}
                for name in ('lint', 'test (3.12)', 'plugin-test', 'windows', 'macos-managed', 'build')]
    if runs is None:
        runs = [{'id': 42, 'head_sha': RELEASE_SHA, 'head_branch': branch,
                 'event': 'push', 'status': 'completed', 'conclusion': 'success'}]

    def fetch(path):
        if path == f'repos/{RELEASE_REPO}':
            return {'default_branch': branch}
        if path == f'repos/{RELEASE_REPO}/git/ref/heads/{branch}':
            return {'object': {'sha': latest_sha}}
        if '/actions/workflows/ci.yml/runs?' in path:
            return {'workflow_runs': runs}
        if path == f'repos/{RELEASE_REPO}/actions/runs/42/jobs?filter=latest&per_page=100':
            return {'total_count': len(jobs), 'jobs': jobs}
        raise AssertionError(f'Unexpected API request: {path}')

    return Mock(side_effect=fetch)


def test_release_readiness_requires_all_six_successful_jobs_without_mutation():
    api = release_api()
    assert release_workflow.verify_release_readiness(
        RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=api) == 42
    assert all(call.args[0].startswith(f'repos/{RELEASE_REPO}') for call in api.call_args_list)
    assert api.call_args_list[-1].args[0] == f'repos/{RELEASE_REPO}/git/ref/heads/main'


def test_release_readiness_accepts_repository_default_branch_name():
    assert release_workflow.verify_release_readiness(
        RELEASE_REPO, 'refs/heads/trunk', RELEASE_SHA, api=release_api(branch='trunk')) == 42


def test_native_completion_does_not_require_post_publication_results(native_candidate):
    record = json.loads((native_candidate / 'docs/release-0.16.0-validation.json').read_text())
    assert record['release_ready'] is False
    assert record['publication_verification'] == {'merged': False, 'published': False}
    assert release_workflow.verify_release_readiness(
        RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api(), root=native_candidate) == 42


@pytest.mark.parametrize('complete', [False, None, 1, 'true', {}, []])
def test_native_validation_rejects_incomplete_or_non_boolean_matrix(native_candidate, complete):
    path = write_native_record(native_candidate, complete=complete)
    record = json.loads(path.read_text())
    record['native_canaries'].pop('runtime_source_sha256')
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match='Native validation.*incomplete'):
        release_workflow.verify_release_readiness(
            RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api())


@pytest.mark.parametrize('include_windsurf', [False, True])
def test_release_016_accepts_explicit_cursor_advisory_without_claiming_complete_coverage(
    native_candidate, include_windsurf,
):
    path = write_cursor_advisory_record(native_candidate)
    record = json.loads(path.read_text())
    if include_windsurf:
        record['native_canaries']['adapters'].append({
            'adapter': 'windsurf', 'status': 'outside_native_validation_scope',
        })
        path.write_text(json.dumps(record))
    original = path.read_bytes()
    assert release_workflow.verify_release_readiness(
        RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api()) == 42
    assert path.read_bytes() == original
    assert json.loads(original)['native_canaries']['native_matrix_complete'] is False


@pytest.mark.parametrize('version', ['0.15.0', '0.16.1', '0.17.0'])
def test_cursor_advisory_is_exclusive_to_release_016(native_candidate, version):
    (native_candidate / 'pyproject.toml').write_text(f'[project]\nversion = "{version}"\n')
    write_cursor_advisory_record(native_candidate, version=version)
    with pytest.raises(ValueError, match='Native validation.*incomplete'):
        release_workflow.verify_release_readiness(
            RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api())


@pytest.mark.parametrize('advisory', [None, [], ['claude'], ['cursor', 'claude'],
                                    ['cursor', 'cursor'], 'cursor', True])
def test_cursor_advisory_requires_its_exact_explicit_declaration(native_candidate, advisory):
    path = write_cursor_advisory_record(native_candidate)
    record = json.loads(path.read_text())
    record['native_canaries']['advisory_adapters'] = advisory
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match='Native validation.*incomplete'):
        release_workflow.verify_release_readiness(
            RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api())


@pytest.mark.parametrize('complete', [None, 0, 1, 'false', [], {}])
def test_cursor_advisory_requires_explicit_false_matrix(native_candidate, complete):
    path = write_cursor_advisory_record(native_candidate)
    record = json.loads(path.read_text())
    record['native_canaries']['native_matrix_complete'] = complete
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match='Native validation.*incomplete'):
        release_workflow.verify_release_readiness(
            RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api())


@pytest.mark.parametrize('adapter', ['claude', 'codex', 'copilot', 'gemini',
                                   'opencode', 'antigravity', 'cursor'])
@pytest.mark.parametrize('change', ['missing', 'duplicate', 'wrong_status'])
def test_cursor_advisory_requires_exact_complete_rows_for_the_other_adapters(
    native_candidate, adapter, change,
):
    path = write_cursor_advisory_record(native_candidate)
    record = json.loads(path.read_text())
    rows = record['native_canaries']['adapters']
    row = next(row for row in rows if row['adapter'] == adapter)
    if change == 'missing':
        rows.remove(row)
    elif change == 'duplicate':
        rows.append(row.copy())
    else:
        row['status'] = 'passed' if adapter == 'cursor' else 'native_validation_incomplete'
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match='Native validation.*incomplete'):
        release_workflow.verify_release_readiness(
            RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api())


@pytest.mark.parametrize('rows', [None, {}, 'cursor', True])
def test_cursor_advisory_requires_an_adapter_list(native_candidate, rows):
    path = write_cursor_advisory_record(native_candidate)
    record = json.loads(path.read_text())
    record['native_canaries']['adapters'] = rows
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match='Native validation.*incomplete'):
        release_workflow.verify_release_readiness(
            RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api())


@pytest.mark.parametrize('row', [None, {}, 'cursor', {'adapter': []},
                               {'adapter': 'unknown', 'status': 'passed'},
                               {'adapter': 'windsurf', 'status': 'passed'}])
def test_cursor_advisory_rejects_malformed_or_additional_unvalidated_adapter_rows(native_candidate, row):
    path = write_cursor_advisory_record(native_candidate)
    record = json.loads(path.read_text())
    record['native_canaries']['adapters'].append(row)
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match='Native validation.*incomplete'):
        release_workflow.verify_release_readiness(
            RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api())


@pytest.mark.parametrize('fingerprint', [None, 'f' * 64])
def test_cursor_advisory_still_requires_the_matching_runtime_fingerprint(native_candidate, fingerprint):
    path = write_cursor_advisory_record(native_candidate)
    record = json.loads(path.read_text())
    record['native_canaries']['runtime_source_sha256'] = fingerprint
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match='Native runtime fingerprint'):
        release_workflow.verify_release_readiness(
            RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api())


@pytest.mark.parametrize('contents', [None, 'not JSON', 'null', '[]', '{}'])
def test_native_validation_record_is_required_and_must_be_valid(native_candidate, contents):
    path = native_candidate / 'docs/release-0.16.0-validation.json'
    if contents is None:
        path.unlink()
    else:
        path.write_text(contents)
    with pytest.raises(ValueError, match='Native validation record'):
        release_workflow.verify_release_readiness(
            RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api())


def test_native_validation_record_must_match_the_candidate_version(native_candidate):
    path = native_candidate / 'docs/release-0.16.0-validation.json'
    record = json.loads(path.read_text())
    record['candidate_version'] = '0.15.0'
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match='does not match candidate 0.16.0'):
        release_workflow.verify_release_readiness(
            RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api())


@pytest.mark.parametrize('native', [None, {}, {'runtime_source_sha256': 'a' * 64}])
def test_native_validation_requires_an_explicit_matrix_result(native_candidate, native):
    path = native_candidate / 'docs/release-0.16.0-validation.json'
    record = json.loads(path.read_text())
    record['native_canaries'] = native
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match='Native validation.*incomplete'):
        release_workflow.verify_release_readiness(
            RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api())


@pytest.mark.parametrize('fingerprint', [None, '', True, 'not hex', 'A' * 64])
def test_native_completion_requires_a_valid_runtime_fingerprint(native_candidate, fingerprint):
    path = native_candidate / 'docs/release-0.16.0-validation.json'
    record = json.loads(path.read_text())
    record['native_canaries']['runtime_source_sha256'] = fingerprint
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match='Native runtime fingerprint.*missing or invalid'):
        release_workflow.verify_release_readiness(
            RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api())


@pytest.mark.parametrize('name', ['otel_hook.py', 'enrichment_connectors.py',
                                 'otel_hooks/runtime/worker.py', 'plugin/opencode.ts'])
def test_native_validation_rejects_changed_runtime_source(native_candidate, name):
    path = native_candidate / name
    path.write_bytes(path.read_bytes() + b'\n# changed\n')
    with pytest.raises(ValueError, match='fingerprint does not match'):
        release_workflow.verify_release_readiness(
            RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api())


def test_native_validation_rejects_new_runtime_modules(native_candidate):
    (native_candidate / 'otel_hooks/new_module.py').write_text('# new runtime source\n')
    with pytest.raises(ValueError, match='fingerprint does not match'):
        release_workflow.verify_release_readiness(
            RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api())


def test_native_validation_rejects_missing_runtime_entrypoint(native_candidate):
    (native_candidate / 'otel_hook.py').unlink()
    with pytest.raises(ValueError, match='Unable to read native runtime source'):
        release_workflow.verify_release_readiness(
            RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api())


def test_native_validation_ignores_validation_release_helper_and_test_only_changes(native_candidate):
    for name in ('docs/release-0.16.0-validation.md', 'scripts/release_workflow.py',
                 'tests/test_release_workflow.py'):
        path = native_candidate / name
        path.parent.mkdir(exist_ok=True)
        path.write_text('# release verification\n')
    path = native_candidate / 'docs/release-0.16.0-validation.json'
    record = json.loads(path.read_text())
    record['validation_notes'] = 'Updated verification record'
    path.write_text(json.dumps(record))
    assert release_workflow.verify_release_readiness(
        RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api()) == 42


def test_native_runtime_fingerprint_normalizes_checkout_line_endings(native_candidate):
    for path in native_candidate.rglob('*'):
        if path.suffix in ('.py', '.ts'):
            path.write_bytes(path.read_bytes().replace(b'\n', b'\r\n'))
    assert release_workflow.verify_release_readiness(
        RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api()) == 42


def test_future_version_uses_its_own_native_validation_record(native_candidate):
    write_native_record(native_candidate, complete=False)
    (native_candidate / 'pyproject.toml').write_text('[project]\nversion = "0.17.0"\n')
    write_native_record(native_candidate, version='0.17.0')
    assert release_workflow.verify_release_readiness(
        RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api()) == 42


def test_future_version_does_not_reuse_an_older_validation_record(native_candidate):
    (native_candidate / 'pyproject.toml').write_text('[project]\nversion = "0.17.0"\n')
    with pytest.raises(ValueError, match='record for 0.17.0 is missing or invalid'):
        release_workflow.verify_release_readiness(
            RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=release_api())


def test_native_fingerprint_command_is_read_only_and_needs_no_github(native_candidate, monkeypatch, capsys):
    record_path = native_candidate / 'docs/release-0.16.0-validation.json'
    original = record_path.read_bytes()
    expected = json.loads(original)['native_canaries']['runtime_source_sha256']
    monkeypatch.setattr(release_workflow.subprocess, 'run', Mock(side_effect=AssertionError('No GitHub client')))
    assert release_workflow.main(['native-fingerprint']) == 0
    assert capsys.readouterr().out == expected + '\n'
    assert record_path.read_bytes() == original


@pytest.mark.parametrize('ref', ['refs/heads/feature', 'refs/tags/v0.16.0', 'main'])
def test_release_readiness_rejects_non_default_branch_before_ci(ref):
    api = release_api()
    with pytest.raises(ValueError, match='default branch'):
        release_workflow.verify_release_readiness(RELEASE_REPO, ref, RELEASE_SHA, api=api)
    assert api.call_count == 1


@pytest.mark.parametrize('missing', ['lint', 'test (3.12)', 'plugin-test', 'windows', 'macos-managed', 'build'])
def test_release_readiness_rejects_each_missing_required_job(missing):
    jobs = [{'name': name, 'status': 'completed', 'conclusion': 'success'}
            for name in release_workflow.REQUIRED_CI_JOBS if name != missing]
    with pytest.raises(ValueError, match='Required CI job'):
        release_workflow.verify_release_readiness(RELEASE_REPO, 'refs/heads/main', RELEASE_SHA,
                                                  api=release_api(jobs=jobs))


@pytest.mark.parametrize(('status', 'conclusion'), [
    ('completed', 'failure'), ('completed', 'skipped'), ('completed', 'cancelled'),
    ('completed', 'timed_out'), ('in_progress', None), ('queued', None),
])
def test_release_readiness_rejects_unsuccessful_platform_job(status, conclusion):
    jobs = [{'name': name, 'status': 'completed', 'conclusion': 'success'}
            for name in release_workflow.REQUIRED_CI_JOBS]
    next(job for job in jobs if job['name'] == 'macos-managed').update(status=status, conclusion=conclusion)
    with pytest.raises(ValueError, match='Required CI job macos-managed'):
        release_workflow.verify_release_readiness(RELEASE_REPO, 'refs/heads/main', RELEASE_SHA,
                                                  api=release_api(jobs=jobs))


def test_release_readiness_rejects_missing_ci():
    with pytest.raises(ValueError, match='No CI push run'):
        release_workflow.verify_release_readiness(RELEASE_REPO, 'refs/heads/main', RELEASE_SHA,
                                                  api=release_api(runs=[]))


@pytest.mark.parametrize('change', [
    {'head_sha': 'b' * 40}, {'head_branch': 'feature'}, {'event': 'pull_request'},
])
def test_release_readiness_does_not_accept_other_commit_or_branch_ci(change):
    run = {'id': 42, 'head_sha': RELEASE_SHA, 'head_branch': 'main',
           'event': 'push', 'status': 'completed', 'conclusion': 'success', **change}
    with pytest.raises(ValueError, match='No CI push run'):
        release_workflow.verify_release_readiness(RELEASE_REPO, 'refs/heads/main', RELEASE_SHA,
                                                  api=release_api(runs=[run]))


@pytest.mark.parametrize(('status', 'conclusion'), [('completed', 'failure'), ('completed', 'skipped'),
                                                    ('in_progress', None), ('queued', None)])
def test_release_readiness_does_not_fall_back_from_latest_run_to_older_success(status, conclusion):
    runs = [{'id': run_id, 'head_sha': RELEASE_SHA, 'head_branch': 'main', 'event': 'push',
             'status': run_status, 'conclusion': result}
            for run_id, run_status, result in [(41, 'completed', 'success'), (42, status, conclusion)]]
    with pytest.raises(ValueError, match='Latest CI run'):
        release_workflow.verify_release_readiness(RELEASE_REPO, 'refs/heads/main', RELEASE_SHA,
                                                  api=release_api(runs=runs))


def test_release_readiness_rejects_branch_head_that_has_advanced():
    with pytest.raises(ValueError, match='current default branch head'):
        release_workflow.verify_release_readiness(RELEASE_REPO, 'refs/heads/main', RELEASE_SHA,
                                                  api=release_api(latest_sha='b' * 40))


def test_release_readiness_rechecks_branch_after_ci_inspection():
    api = release_api()
    calls = 0
    original = api.side_effect

    def advancing(path):
        nonlocal calls
        if '/git/ref/' in path:
            calls += 1
            if calls == 2:
                return {'object': {'sha': 'b' * 40}}
        return original(path)

    api.side_effect = advancing
    with pytest.raises(ValueError, match='current default branch head'):
        release_workflow.verify_release_readiness(RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=api)


def test_github_release_inspection_uses_get_only():
    runner = Mock(return_value=Mock(returncode=0, stdout='{"default_branch":"main"}', stderr=''))
    assert release_workflow._github_json('repos/example/hooks', runner=runner) == {'default_branch': 'main'}
    assert runner.call_args.args[0] == ['gh', 'api', '--method', 'GET', 'repos/example/hooks']


def test_github_release_inspection_fails_closed_without_raw_auth_output():
    runner = Mock(return_value=Mock(returncode=1, stdout='', stderr='sensitive diagnostic text'))
    with pytest.raises(ValueError, match='Unable to read GitHub release prerequisites') as error:
        release_workflow._github_json('repos/example/hooks', runner=runner)
    assert 'sensitive diagnostic text' not in str(error.value)


def test_release_workflow_requires_readiness_before_tag_and_does_not_delete_branches():
    workflow = (Path(__file__).resolve().parent.parent / '.github/workflows/release.yml').read_text()
    assert 'needs: [verify, test]' in workflow
    release_job = workflow.split('\n  release:\n', 1)[1].split('\n  publish:\n', 1)[0]
    assert release_job.index('verify-readiness') < release_job.index('Create and push tag')
    assert 'git diff --quiet' in release_job
    assert 'git push origin HEAD' not in release_job
    assert 'Delete merged branches' not in workflow
    assert 'gh api -X DELETE' not in workflow


@pytest.mark.parametrize('payload', ['not JSON', '[]', 'null'])
def test_github_release_inspection_rejects_malformed_response(payload):
    runner = Mock(return_value=Mock(returncode=0, stdout=payload, stderr=''))
    with pytest.raises(ValueError, match='Invalid GitHub release prerequisite response'):
        release_workflow._github_json('repos/example/hooks', runner=runner)


def test_release_readiness_rejects_truncated_jobs():
    original = release_api()

    def truncated(path):
        response = original(path)
        if path.endswith('/jobs?filter=latest&per_page=100'):
            return {**response, 'total_count': 101}
        return response

    with pytest.raises(ValueError, match='Incomplete CI job response'):
        release_workflow.verify_release_readiness(RELEASE_REPO, 'refs/heads/main', RELEASE_SHA, api=truncated)


def test_release_readiness_rejects_duplicate_required_job():
    jobs = [{'name': name, 'status': 'completed', 'conclusion': 'success'}
            for name in release_workflow.REQUIRED_CI_JOBS]
    jobs.append(dict(jobs[0]))
    with pytest.raises(ValueError, match='Required CI job lint'):
        release_workflow.verify_release_readiness(RELEASE_REPO, 'refs/heads/main', RELEASE_SHA,
                                                  api=release_api(jobs=jobs))


@pytest.mark.parametrize('annotated', [False, True])
def test_release_tag_must_resolve_to_checked_commit(annotated):
    tag_sha = 'b' * 40
    responses = {f'repos/{RELEASE_REPO}/git/ref/tags/v0.16.0': {
        'object': {'type': 'tag' if annotated else 'commit', 'sha': tag_sha if annotated else RELEASE_SHA}}}
    if annotated:
        responses[f'repos/{RELEASE_REPO}/git/tags/{tag_sha}'] = {'object': {'type': 'commit', 'sha': RELEASE_SHA}}
    api = Mock(side_effect=lambda path: responses[path])
    assert release_workflow.verify_release_tag(RELEASE_REPO, '0.16.0', RELEASE_SHA, api=api) == RELEASE_SHA


@pytest.mark.parametrize('annotated', [False, True])
def test_release_tag_that_moved_is_rejected(annotated):
    tag_sha = 'b' * 40
    responses = {f'repos/{RELEASE_REPO}/git/ref/tags/v0.16.0': {
        'object': {'type': 'tag' if annotated else 'commit', 'sha': tag_sha}}}
    if annotated:
        responses[f'repos/{RELEASE_REPO}/git/tags/{tag_sha}'] = {'object': {'type': 'commit', 'sha': 'c' * 40}}
    with pytest.raises(ValueError, match='release tag does not match the checked commit'):
        release_workflow.verify_release_tag(RELEASE_REPO, '0.16.0', RELEASE_SHA,
                                            api=Mock(side_effect=lambda path: responses[path]))


@pytest.mark.parametrize('target', [None, {}, {'type': 'tree', 'sha': RELEASE_SHA},
                                     {'type': 'commit', 'sha': 'invalid'}])
def test_release_tag_requires_complete_commit_provenance(target):
    with pytest.raises(ValueError, match='Invalid release tag target'):
        release_workflow.verify_release_tag(RELEASE_REPO, '0.16.0', RELEASE_SHA,
                                            api=Mock(return_value={'object': target}))


def test_release_tag_cycle_fails_closed():
    api = Mock(return_value={'object': {'type': 'tag', 'sha': 'b' * 40}})
    with pytest.raises(ValueError, match='Invalid release tag target'):
        release_workflow.verify_release_tag(RELEASE_REPO, '0.16.0', RELEASE_SHA, api=api)
    assert api.call_count == 2


def test_release_workflow_all_checkouts_and_uploads_keep_checked_source():
    workflow = (Path(__file__).resolve().parent.parent / '.github/workflows/release.yml').read_text()
    for checkout in workflow.split('- uses: actions/checkout@v4\n')[1:]:
        assert 'ref: ${{ github.sha }}' in checkout.split('\n      -', 1)[0]
    publish = workflow.split('\n  publish:\n', 1)[1]
    assert publish.index('verify-tag') < publish.index('Publish to PyPI')
    release = workflow.split('\n  release:\n', 1)[1].split('\n  publish:\n', 1)[0]
    assert 'git rev-parse HEAD' in release
    assert release.index('verify-tag') < release.index('Create GitHub Release')


@pytest.mark.parametrize('payload', ['$(touch injected-marker)', '\"; touch injected-marker; #'])
def test_release_version_input_cannot_execute_shell_code(tmp_path, payload):
    import os
    import shutil
    import subprocess
    import textwrap

    root = Path(__file__).resolve().parent.parent
    workflow = (root / '.github/workflows/release.yml').read_text()
    step = workflow.split('      - name: Determine version\n', 1)[1].split('      - name:', 1)[0]
    script = textwrap.dedent(step.split('        run: |\n', 1)[1])
    assert '${{ inputs.' not in script
    (tmp_path / 'scripts').mkdir()
    shutil.copy(root / 'scripts/release_workflow.py', tmp_path / 'scripts/release_workflow.py')
    result = subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', script], cwd=tmp_path,
                            env={**os.environ, 'RELEASE_VERSION_INPUT': payload,
                                 'RELEASE_FORCE_INPUT': '', 'GITHUB_OUTPUT': str(tmp_path / 'outputs')},
                            text=True, capture_output=True)
    assert result.returncode != 0
    assert 'version must be in semver format' in result.stderr
    assert not (tmp_path / 'injected-marker').exists()
