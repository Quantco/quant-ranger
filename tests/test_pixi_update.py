import itertools
import json
import os
import stat
import subprocess
import sys
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, cast

import pytest
from pydantic import ValidationError

from quant_ranger._impl.github import (
    MAX_PULL_REQUEST_COMMENT_LENGTH,
    GitHubClient,
    PullRequestOptions,
)
from quant_ranger._impl.helpers import CommandError, ExecOutput
from quant_ranger._impl.logger import LogLevel, PrefixLogger
from quant_ranger._impl.models import (
    RepositoryRef,
    Schedule,
    Status,
    UpdateOutcome,
    UpdateResult,
)
from quant_ranger._impl.runtime import RunContext
from quant_ranger._impl.testing import (
    FakeGitHubClient,
    FakeKeychain,
    RecordingCheckout,
    RecordingLogger,
)
from quant_ranger._impl.updaters import PixiUpdateUpdater
from quant_ranger._impl.updaters._pixi_update import _auth as pixi_auth
from quant_ranger._impl.updaters._pixi_update import (
    _checkout_copy as checkout_copy_module,
)
from quant_ranger._impl.updaters._pixi_update import _update as pixi_update
from quant_ranger._impl.updaters._pixi_update._checkout_copy import (
    LockfileCopyError,
    checkout_copy,
    copy_back_lockfile,
)
from quant_ranger._impl.updaters._pixi_update._update import (
    MAX_PULL_REQUEST_BODY_LENGTH,
    PIXI_UPDATE_TIMEOUT_SECONDS,
    PixiGroup,
    PixiLockfile,
    PixiManifest,
    PixiUpdateItem,
    PixiUpdateOptions,
    truncate_pull_request_body,
)
from quant_ranger.site_config import SiteConfig


def parse_pixi_manifest(contents: str) -> PixiManifest:
    try:
        parsed = tomllib.loads(contents)
        return PixiManifest.model_validate(parsed)
    except (ValidationError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"Invalid pixi.toml: {error}") from error


def _pixi_update_updater() -> PixiUpdateUpdater:
    return PixiUpdateUpdater(PixiUpdateOptions())


@pytest.fixture(autouse=True)
def pixi_sandbox_paths(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> dict[str, Path]:
    cache = tmp_path / "rattler-cache"
    auth = tmp_path / ".rattler" / "credentials.json"
    auth.parent.mkdir()
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    if "real_pixi_info" not in request.keywords:
        monkeypatch.setattr(
            "quant_ranger._impl.updaters._pixi_update._update._pixi_info",
            lambda: {
                "cache_dir": str(cache),
                "auth_dir": str(auth),
                "config_locations": [],
            },
        )
    return {"auth": auth, "cache": cache}


def test_parse_manifest_uses_defaults_without_section() -> None:
    manifest = parse_pixi_manifest(
        """
        [project]
        platforms = ["linux-64"]
        """
    )
    config = manifest.tool.update

    assert config.autoupdate_branch_prefix == "pixi-update"
    assert config.autoupdate_commit_message == "chore: Update pixi lockfile"
    assert config.autoupdate_pull_request_labels == ["dependencies"]
    assert config.autoupdate_schedule == "monthly"
    assert config.ignore_environments == []
    assert config.ignore_platforms == []
    assert config.group is None
    assert list(manifest.environments) == ["default"]


def test_parse_manifest_reads_update_section() -> None:
    manifest = parse_pixi_manifest(
        """
        [tool.update]
        autoupdate-branch-prefix = "pixi-lock"
        autoupdate-commit-message = "chore: Bump pixi lock"
        autoupdate-pull-request-labels = ["dependencies", "pixi"]
        autoupdate-schedule = "weekly"
        ignore-environments = ["docs"]
        ignore-platforms = ["win-64"]
        """
    )
    config = manifest.tool.update

    assert config.autoupdate_branch_prefix == "pixi-lock"
    assert config.autoupdate_commit_message == "chore: Bump pixi lock"
    assert config.autoupdate_pull_request_labels == ["dependencies", "pixi"]
    assert config.autoupdate_schedule == Schedule.WEEKLY
    assert config.ignore_environments == ["docs"]
    assert config.ignore_platforms == ["win-64"]
    assert config.group is None


@pytest.mark.parametrize("group", ["workspace", "backend_2-x"])
def test_parse_manifest_reads_group(group: str) -> None:
    manifest = parse_pixi_manifest(
        f"""
        [tool.update]
        group = "{group}"
        """
    )

    assert manifest.tool.update.group == group


@pytest.mark.parametrize(
    "group",
    [
        "",
        "   ",
        "with space",
        "with\ttab",
        "new\nline",
        "-leading-dash",
        "///",
        "nested/group",
        "trailing-slash/",
        "double..dot",
        "suffix.lock",
    ],
)
def test_parse_manifest_rejects_invalid_group(group: str) -> None:
    with pytest.raises(ValueError, match="Invalid pixi.toml"):
        parse_pixi_manifest(
            f"""
            [tool.update]
            group = {json.dumps(group)}
            """
        )


def test_parse_manifest_rejects_invalid_toml() -> None:
    with pytest.raises(ValueError, match="Invalid pixi.toml"):
        parse_pixi_manifest("[")


def test_parse_manifest_rejects_invalid_update_config() -> None:
    with pytest.raises(ValueError, match="Invalid pixi.toml"):
        parse_pixi_manifest(
            """
            [tool.update]
            unknown = "field"
            """
        )


def test_truncate_pull_request_body_leaves_short_body_unchanged() -> None:
    body = "# Updates\n\n- bumped foo from 1.0 to 1.1\n"

    assert truncate_pull_request_body(body) == body


def test_truncate_pull_request_body_leaves_body_at_limit_unchanged() -> None:
    body = "a" * MAX_PULL_REQUEST_BODY_LENGTH

    assert truncate_pull_request_body(body) == body


def test_truncate_pull_request_body_keeps_oversized_body_within_limit() -> None:
    body = "a" * (MAX_PULL_REQUEST_BODY_LENGTH + 1_000)

    assert len(truncate_pull_request_body(body)) <= MAX_PULL_REQUEST_BODY_LENGTH


def test_truncate_pull_request_body_adds_warning_notice() -> None:
    result = truncate_pull_request_body("x" * (MAX_PULL_REQUEST_BODY_LENGTH + 1))

    assert result.startswith("> [!WARNING]")
    assert f"{MAX_PULL_REQUEST_BODY_LENGTH} characters" in result


def test_truncate_pull_request_body_appends_truncation_marker() -> None:
    result = truncate_pull_request_body("x" * (MAX_PULL_REQUEST_BODY_LENGTH + 1))

    assert result.endswith("*... (truncated)*")


def test_truncate_pull_request_body_truncates_at_line_boundary() -> None:
    long_line = "word " * 20_000
    body = f"intact line\n{long_line}"

    result = truncate_pull_request_body(body)

    assert "intact line" in result
    assert "word word" not in result


def test_pixi_update_creates_pull_request_for_nested_lockfile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    project = write_pixi_project(
        tmp_path,
        directory="subproject",
        config="""
        autoupdate-branch-prefix = "pixi-lock"
        autoupdate-commit-message = "chore: Bump pixi lock"
        autoupdate-pull-request-labels = ["dependencies", "pixi"]
        ignore-environments = ["docs"]
        ignore-platforms = ["win-64"]
        """,
        environments=["default", "docs", "lint"],
        platforms=["linux-64", "osx-arm64", "win-64"],
    )
    command_calls: list[dict[str, Any]] = []
    workspace_manifests: list[str] = []

    def fake_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        command_calls.append({"command": command, **kwargs})
        workspace_manifests.append((kwargs["cwd"] / "pixi.toml").read_text())
        if command[0] == "pixi":
            return ExecOutput(exit_code=0, stdout='{"changed": true}', stderr="")
        raise AssertionError(f"Unexpected command: {command}")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_exec,
    )
    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_exec_output_silently",
        lambda command, **kwargs: ExecOutput(
            exit_code=0, stdout="### Updated packages\n", stderr=""
        ),
    )

    task_run = run_update_task(
        tmp_path,
        path="subproject/pixi.lock",
        branch="release",
        publish_changes=False,
    )

    assert task_run.result.result == Status.UPDATED
    assert task_run.checkout.added_paths == ["subproject/pixi.lock"]
    assert len(command_calls) == 1
    cache_dir = _assert_task_cache(command_calls[0])
    workspace_project = _assert_runs_in_checkout_copy(command_calls[0], tmp_path)
    assert workspace_project.relative_to(workspace_project.parents[1]) == Path(
        tmp_path.name, "subproject"
    )
    assert workspace_manifests == [(project / "pixi.toml").read_text()]
    assert not workspace_project.exists()
    assert command_calls[0] == {
        "command": [
            "pixi",
            "update",
            "--no-progress",
            "--json",
            "--no-install",
            "--manifest-path",
            str(workspace_project / "pixi.toml"),
            "-e",
            "default",
            "-e",
            "lint",
            "-p",
            "linux-64",
            "-p",
            "osx-arm64",
        ],
        "cwd": workspace_project,
        "env": {
            "PIXI_CACHE_DIR": str(cache_dir),
            "HOME": os.environ["HOME"],
        },
        "read_exec_paths": (
            cache_dir,
            *pixi_update.MACOS_SANDBOX_PATHS.read_exec_paths,
        ),
        "logger": command_calls[0]["logger"],
        "network": True,
        "read_paths": (),
        "redact": (),
        "read_write_paths": (workspace_project, cache_dir),
        "timeout": PIXI_UPDATE_TIMEOUT_SECONDS,
        "tempdir": True,
    }
    task_logger = command_calls[0]["logger"]
    assert isinstance(task_logger, PrefixLogger)
    assert task_logger.logger is task_run.logger
    assert task_run.github_client.pull_request_calls == [
        {
            "checkout": task_run.checkout,
            "options": PullRequestOptions(
                title="chore: Bump pixi lock (subproject/pixi.lock)",
                body="### Updated packages",
                source_branch="pixi-lock/subproject/pixi.toml",
                target_branch="release",
                labels=["dependencies", "pixi"],
                quant_ranger_id="pixi-update",
            ),
            "logger": task_logger,
            "publish_changes": False,
        }
    ]


@pytest.mark.parametrize(
    ("manifest_path", "expected"),
    [
        ("pixi.toml", "pixi.toml"),
        ("subproject/pixi.toml", "subproject/pixi.toml"),
        (".github/assets/rattler/pixi.toml", "_github/assets/rattler/pixi.toml"),
        ("a/..hidden/pixi.toml", "a/_.hidden/pixi.toml"),
        ("deps.lock/pixi.toml", "deps_lock/pixi.toml"),
    ],
)
def test_branch_path_yields_valid_git_branch_name(
    manifest_path: str, expected: str
) -> None:
    branch_path = pixi_update._branch_path(PurePosixPath(manifest_path))

    assert branch_path == expected
    subprocess.run(
        ["git", "check-ref-format", "--branch", f"pixi-update/{branch_path}"],
        check=True,
        capture_output=True,
    )


def test_pixi_update_groups_lockfiles_sharing_a_group(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    write_pixi_project(
        tmp_path,
        config='group = "workspace"',
    )
    write_pixi_project(
        tmp_path,
        directory="subproject",
        config='group = "workspace"',
    )

    def fake_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        del kwargs
        return ExecOutput(exit_code=0, stdout='{"changed": true}', stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_exec,
    )
    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_exec_output_silently",
        lambda command, **kwargs: ExecOutput(
            exit_code=0,
            stdout=f"### Updated packages in {kwargs.get('cwd')}\n",
            stderr="",
        ),
    )

    task_runs = run_update_tasks(
        tmp_path,
        paths=["pixi.lock", "subproject/pixi.lock"],
    )

    assert [task_run.result.result for task_run in task_runs] == [Status.UPDATED]
    # Both lockfiles are published through one grouped pull request.
    pull_request_calls = task_runs[0].github_client.pull_request_calls
    assert len(pull_request_calls) == 1
    options = cast(PullRequestOptions, pull_request_calls[0]["options"])
    assert options.source_branch == "pixi-update/group/workspace"
    assert options.title == "chore: Update pixi lockfile (workspace)"
    assert "## `pixi.toml`" in options.body
    assert "## `subproject/pixi.toml`" in options.body
    # The repository is cloned once, not once per lockfile.
    assert task_runs[0].github_client.clone_calls == [
        RepositoryRef(owner="quantco", name="example", branch="main")
    ]
    assert task_runs[0].checkout.added_paths == ["pixi.lock", "subproject/pixi.lock"]


def _run_group_with_report_sizes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sizes: Mapping[str, int],
) -> PullRequestOptions:
    """Publish a group whose lockfile reports have the given sizes by directory."""
    for directory in sizes:
        write_pixi_project(tmp_path, directory=directory, config='group = "workspace"')

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        lambda command, **kwargs: ExecOutput(
            exit_code=0, stdout='{"changed": true}', stderr=""
        ),
    )

    def fake_report(command: list[str], **kwargs: Any) -> ExecOutput:
        directory = kwargs["cwd"].relative_to(tmp_path).as_posix()
        size = sizes[directory]
        # Many short lines, so that truncation can snap to a line boundary.
        report = "\n".join(["x" * 99] * (size // 100))
        return ExecOutput(exit_code=0, stdout=report, stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_exec_output_silently",
        fake_report,
    )

    task_runs = run_update_tasks(
        tmp_path,
        paths=[
            "pixi.lock" if directory == "." else f"{directory}/pixi.lock"
            for directory in sizes
        ],
    )
    (call,) = task_runs[0].github_client.pull_request_calls
    return cast(PullRequestOptions, call["options"])


def _section_headings(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith("## ")]


def test_pixi_update_group_keeps_fitting_report_in_body(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    options = _run_group_with_report_sizes(
        monkeypatch, tmp_path, {"a": 20_000, "b": 20_000}
    )

    assert options.comments == ()
    assert _section_headings(options.body) == [
        "## `a/pixi.toml`",
        "## `b/pixi.toml`",
    ]


def test_pixi_update_group_moves_overflowing_sections_to_comments(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    options = _run_group_with_report_sizes(
        monkeypatch,
        tmp_path,
        {"a": 50_000, "b": 20_000, "c": 20_000, "d": 30_000},
    )

    assert len(options.body) <= MAX_PULL_REQUEST_BODY_LENGTH
    assert _section_headings(options.body) == ["## `a/pixi.toml`"]
    assert "> - `b/pixi.toml`\n> - `c/pixi.toml`\n> - `d/pixi.toml`" in options.body
    # Sections are never split, and packed into as few comments as possible.
    assert [_section_headings(comment) for comment in options.comments] == [
        ["## `b/pixi.toml`", "## `c/pixi.toml`"],
        ["## `d/pixi.toml`"],
    ]
    assert "truncated" not in "".join([options.body, *options.comments])
    assert all(
        len(comment) <= MAX_PULL_REQUEST_COMMENT_LENGTH for comment in options.comments
    )


def test_pixi_update_group_truncates_section_too_long_for_a_comment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    options = _run_group_with_report_sizes(
        monkeypatch, tmp_path, {"a": 70_000, "b": 1_000}
    )

    # Keeping the sections in order leaves the first, oversized one out of the body.
    assert _section_headings(options.body) == []
    assert [_section_headings(comment) for comment in options.comments] == [
        ["## `a/pixi.toml`"],
        ["## `b/pixi.toml`"],
    ]
    first_comment = options.comments[0]
    assert len(first_comment) <= MAX_PULL_REQUEST_COMMENT_LENGTH
    assert first_comment.startswith("## `a/pixi.toml`\n\n> [!WARNING]\n> This report")
    assert first_comment.endswith("*... (truncated)*")


_GROUP_WARNINGS = [
    "The manifests of group `workspace` set different `autoupdate-schedule` values; "
    "using `weekly` from `a/pixi.toml`."
]


def _report(size: int) -> str:
    """Return a report of exactly `size` characters made of short lines."""
    return (("x" * 99 + "\n") * (size // 100 + 1))[:size]


def _group_options(
    reports: Mapping[str, str], *, warnings: Sequence[str]
) -> PullRequestOptions:
    """Build the pull request of a group whose lockfiles have the given reports."""
    group = PixiGroup(
        name="workspace",
        branch_prefix="pixi-update",
        commit_message="chore: Update pixi lockfile",
        schedule=Schedule.MONTHLY,
        labels=[],
        warnings=list(warnings),
    )
    updates = [
        pixi_update.LockfileUpdate(
            PixiLockfile(
                path=PurePosixPath(directory) / "pixi.lock",
                manifest=parse_pixi_manifest(""),
            ),
            UpdateOutcome(result=Status.UPDATED),
            report=report,
        )
        for directory, report in reports.items()
    ]
    return pixi_update._group_pull_request_options(group, updates, target_branch=None)


def _assert_valid_split(
    options: PullRequestOptions,
    reports: Mapping[str, str],
    *,
    warnings: Sequence[str],
) -> None:
    """Check the guarantees of a group's body and comments."""
    body, comments = options.body, list(options.comments)
    assert len(body) <= MAX_PULL_REQUEST_BODY_LENGTH
    assert all(len(comment) <= MAX_PULL_REQUEST_COMMENT_LENGTH for comment in comments)
    if warnings:
        assert body.startswith("> [!WARNING]\n")
        assert all(warning in body for warning in warnings)
    else:
        assert "[!WARNING]" not in body

    # Every section appears exactly once, in order, across body and comments.
    headings = {directory: f"## `{directory}/pixi.toml`" for directory in reports}
    assert [
        heading for text in [body, *comments] for heading in _section_headings(text)
    ] == list(headings.values())

    in_comments = [
        directory
        for directory, heading in headings.items()
        if any(heading in comment for comment in comments)
    ]
    if comments:
        # The note ends the body and lists exactly the sections in the comments.
        listed = "\n".join(f"> - `{directory}/pixi.toml`" for directory in in_comments)
        assert "> [!NOTE]\n" in body
        assert body.endswith(listed)
    else:
        assert "[!NOTE]" not in body

    # Sections are never split, unless one is too long for a comment on its own.
    for directory, report in reports.items():
        section = f"{headings[directory]}\n\n{report}"
        if directory not in in_comments:
            assert section in body
        elif len(section) <= MAX_PULL_REQUEST_COMMENT_LENGTH:
            assert sum(section in comment for comment in comments) == 1

    # Comments are packed: the next comment's first section would not fit.
    for current, following in itertools.pairwise(comments):
        first_section = following.split("\n\n## `", 1)[0]
        assert (
            len(current) + len("\n\n") + len(first_section)
            > MAX_PULL_REQUEST_COMMENT_LENGTH
        )


@pytest.mark.parametrize("warnings", [[], _GROUP_WARNINGS], ids=["plain", "warnings"])
@pytest.mark.parametrize(
    "sizes",
    [
        {"a": 100},
        {"a": 30_000, "b": 30_000},
        {"a": 50_000, "b": 20_000, "c": 20_000, "d": 30_000},
        {"a": 70_000, "b": 1_000},
        {"a": 1_000, "b": 70_000, "c": 1_000},
        {"a": 64_000, "b": 64_000, "c": 64_000},
        {f"p{index:02}": 3_000 for index in range(60)},
    ],
)
def test_group_report_split_keeps_guarantees(
    sizes: Mapping[str, int], warnings: list[str]
) -> None:
    reports = {directory: _report(size) for directory, size in sizes.items()}

    options = _group_options(reports, warnings=warnings)

    _assert_valid_split(options, reports, warnings=warnings)


@pytest.mark.parametrize("warnings", [[], _GROUP_WARNINGS], ids=["plain", "warnings"])
@pytest.mark.parametrize("overflow", [0, 1])
def test_group_report_overflows_only_beyond_the_limit(
    warnings: list[str], overflow: int
) -> None:
    base = len(_group_options({"a": "", "b": ""}, warnings=warnings).body)
    reports = {
        "a": _report(1_000),
        "b": _report(MAX_PULL_REQUEST_BODY_LENGTH - base - 1_000 + overflow),
    }

    options = _group_options(reports, warnings=warnings)

    _assert_valid_split(options, reports, warnings=warnings)
    if overflow:
        assert _section_headings(options.body) == ["## `a/pixi.toml`"]
        assert len(options.comments) == 1
    else:
        assert len(options.body) == MAX_PULL_REQUEST_BODY_LENGTH
        assert options.comments == ()


@pytest.mark.parametrize("warnings", [[], _GROUP_WARNINGS], ids=["plain", "warnings"])
@pytest.mark.parametrize("overflow", [0, 1])
def test_group_report_counts_the_note_against_the_limit(
    warnings: list[str], overflow: int
) -> None:
    # Measure the body that holds empty sections `a` and `b` plus the note for `c`.
    with_note = len(
        _group_options(
            {"a": "", "b": "", "c": _report(MAX_PULL_REQUEST_BODY_LENGTH)},
            warnings=warnings,
        ).body
    )
    reports = {
        "a": _report(MAX_PULL_REQUEST_BODY_LENGTH - with_note + overflow),
        "b": "",
        "c": _report(1_000),
    }

    options = _group_options(reports, warnings=warnings)

    _assert_valid_split(options, reports, warnings=warnings)
    if overflow:
        # `a` and `b` alone would fit, but not together with the note.
        assert _section_headings(options.body) == ["## `a/pixi.toml`"]
    else:
        assert len(options.body) == MAX_PULL_REQUEST_BODY_LENGTH
        assert _section_headings(options.body) == [
            "## `a/pixi.toml`",
            "## `b/pixi.toml`",
        ]


def test_pixi_update_keeps_ungrouped_lockfiles_separate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    write_pixi_project(tmp_path)
    write_pixi_project(tmp_path, directory="subproject")

    def fake_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        del kwargs
        return ExecOutput(exit_code=0, stdout='{"changed": true}', stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_exec,
    )
    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_exec_output_silently",
        lambda command, **kwargs: ExecOutput(
            exit_code=0, stdout="### Updated packages\n", stderr=""
        ),
    )

    task_runs = run_update_tasks(
        tmp_path,
        paths=["pixi.lock", "subproject/pixi.lock"],
    )

    assert [task_run.result.result for task_run in task_runs] == [
        Status.UPDATED,
        Status.UPDATED,
    ]
    pull_request_calls = task_runs[0].github_client.pull_request_calls
    assert len(pull_request_calls) == 2
    assert [
        cast(PullRequestOptions, call["options"]).source_branch
        for call in pull_request_calls
    ] == ["pixi-update/pixi.toml", "pixi-update/subproject/pixi.toml"]
    assert task_runs[0].github_client.clone_calls == [
        RepositoryRef(owner="quantco", name="example", branch="main"),
        RepositoryRef(owner="quantco", name="example", branch="main"),
    ]


def test_pixi_update_group_skips_up_to_date_lockfiles(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    write_pixi_project(tmp_path, config='group = "workspace"')
    write_pixi_project(
        tmp_path,
        directory="subproject",
        config='group = "workspace"',
    )

    def fake_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        # Pixi runs in a copy of the checkout, so match on the project directory.
        changed = Path(kwargs["cwd"]).name == "subproject"
        stdout = '{"changed": true}' if changed else "{}"
        return ExecOutput(exit_code=0, stdout=stdout, stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_exec,
    )
    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_exec_output_silently",
        lambda command, **kwargs: ExecOutput(
            exit_code=0, stdout="### Updated packages\n", stderr=""
        ),
    )

    task_runs = run_update_tasks(
        tmp_path,
        paths=["pixi.lock", "subproject/pixi.lock"],
    )

    assert [task_run.result.result for task_run in task_runs] == [Status.UPDATED]
    pull_request_calls = task_runs[0].github_client.pull_request_calls
    assert len(pull_request_calls) == 1
    options = cast(PullRequestOptions, pull_request_calls[0]["options"])
    assert options.source_branch == "pixi-update/group/workspace"
    assert "subproject/pixi.toml" in options.body
    # Only the changed lockfile is staged and reported; the up-to-date one is not.
    assert "## `pixi.toml`" not in options.body
    assert task_runs[0].checkout.added_paths == ["subproject/pixi.lock"]


def test_pixi_update_group_without_changes_opens_no_pull_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    write_pixi_project(tmp_path, config='group = "workspace"')
    write_pixi_project(tmp_path, directory="subproject", config='group = "workspace"')

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        lambda command, **kwargs: ExecOutput(exit_code=0, stdout="{}", stderr=""),
    )

    task_runs = run_update_tasks(
        tmp_path,
        paths=["pixi.lock", "subproject/pixi.lock"],
    )

    assert [task_run.result.result for task_run in task_runs] == [Status.UP_TO_DATE]
    assert task_runs[0].github_client.pull_request_calls == []
    assert task_runs[0].checkout.added_paths == []


def test_pixi_update_group_unexpected_error_fails_whole_group(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    write_pixi_project(tmp_path, config='group = "workspace"')
    write_pixi_project(tmp_path, directory="subproject", config='group = "workspace"')
    subproject = tmp_path / "subproject"

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        lambda command, **kwargs: ExecOutput(
            exit_code=0, stdout='{"changed": true}', stderr=""
        ),
    )

    def fake_diff(command: list[str], **kwargs: Any) -> ExecOutput:
        if Path(kwargs["cwd"]) == subproject:
            # An unexpected error outside the handled update failure path.
            raise RuntimeError("diff tool exploded")
        return ExecOutput(exit_code=0, stdout="### Updated packages\n", stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_exec_output_silently",
        fake_diff,
    )

    task_runs = run_update_tasks(
        tmp_path,
        paths=["pixi.lock", "subproject/pixi.lock"],
    )

    # Unlike a failing `pixi update`, an unexpected error aborts the whole group.
    (task_run,) = task_runs
    assert task_run.result.result == Status.FAILURE
    assert task_run.result.message == "diff tool exploded"
    assert task_run.github_client.pull_request_calls == []


def test_pixi_update_group_reports_skipped_when_pull_request_is_not_created(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    write_pixi_project(tmp_path, config='group = "workspace"')
    write_pixi_project(
        tmp_path,
        directory="subproject",
        config='group = "workspace"',
    )

    def fake_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        del kwargs
        return ExecOutput(exit_code=0, stdout='{"changed": true}', stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_exec,
    )
    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_exec_output_silently",
        lambda command, **kwargs: ExecOutput(
            exit_code=0, stdout="### Updated packages\n", stderr=""
        ),
    )

    task_runs = run_update_tasks(
        tmp_path,
        paths=["pixi.lock", "subproject/pixi.lock"],
        github_client=FakeGitHubClient(pr_opened=False),
    )

    assert [task_run.result.result for task_run in task_runs] == [Status.SKIPPED]
    assert task_runs[0].result.output is None


def test_pixi_update_group_failure_isolates_other_lockfiles(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    write_pixi_project(tmp_path, config='group = "workspace"')
    write_pixi_project(
        tmp_path,
        directory="subproject",
        config='group = "workspace"',
    )

    def fake_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        if Path(kwargs["cwd"]).name == "subproject":
            raise CommandError(
                "pixi update failed",
                ExecOutput(exit_code=1, stdout="", stderr="boom"),
            )
        return ExecOutput(exit_code=0, stdout='{"changed": true}', stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_exec,
    )
    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_exec_output_silently",
        lambda command, **kwargs: ExecOutput(
            exit_code=0, stdout="### Updated packages\n", stderr=""
        ),
    )

    task_runs = run_update_tasks(
        tmp_path,
        paths=["pixi.lock", "subproject/pixi.lock"],
    )

    assert [task_run.result.result for task_run in task_runs] == [Status.FAILURE]
    assert task_runs[0].result.message == (
        "subproject/pixi.lock: pixi update failed "
        "(the other changed lockfiles were published)"
    )
    pull_request_calls = task_runs[0].github_client.pull_request_calls
    assert len(pull_request_calls) == 1
    options = cast(PullRequestOptions, pull_request_calls[0]["options"])
    assert "## `pixi.toml`" in options.body
    assert "subproject/pixi.toml" not in options.body


def test_pixi_update_group_reports_every_failing_lockfile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    write_pixi_project(tmp_path, config='group = "workspace"')
    write_pixi_project(tmp_path, directory="subproject", config='group = "workspace"')

    def fake_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        raise CommandError(
            "pixi update failed",
            ExecOutput(exit_code=1, stdout="", stderr="boom"),
        )

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_exec,
    )

    task_runs = run_update_tasks(
        tmp_path,
        paths=["pixi.lock", "subproject/pixi.lock"],
    )

    (task_run,) = task_runs
    assert task_run.result.result == Status.FAILURE
    assert task_run.result.message == (
        "pixi.lock: pixi update failed; subproject/pixi.lock: pixi update failed"
    )
    assert task_run.github_client.pull_request_calls == []


def test_pixi_update_group_uses_first_manifest_and_warns_about_conflicts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    write_pixi_project(
        tmp_path,
        config=(
            'group = "workspace"\n'
            'autoupdate-commit-message = "chore: One"\n'
            'autoupdate-branch-prefix = "pixi-update"\n'
            'autoupdate-schedule = "monthly"\n'
            'autoupdate-pull-request-labels = ["dependencies", "pixi"]'
        ),
    )
    write_pixi_project(
        tmp_path,
        directory="subproject",
        config=(
            'group = "workspace"\n'
            'autoupdate-commit-message = "chore: Two"\n'
            'autoupdate-branch-prefix = "other-prefix"\n'
            'autoupdate-schedule = "weekly"\n'
            'autoupdate-pull-request-labels = ["pixi", "subproject"]'
        ),
    )

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        lambda command, **kwargs: ExecOutput(
            exit_code=0, stdout='{"changed": true}', stderr=""
        ),
    )
    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_exec_output_silently",
        lambda command, **kwargs: ExecOutput(
            exit_code=0, stdout="### Updated packages\n", stderr=""
        ),
    )

    # The monthly run updates both lockfiles because the group follows the
    # schedule of its first manifest.
    task_runs = run_update_tasks(
        tmp_path,
        paths=["subproject/pixi.lock", "pixi.lock"],
        schedule=Schedule.MONTHLY,
    )

    assert [task_run.result.result for task_run in task_runs] == [Status.UPDATED]
    (call,) = task_runs[0].github_client.pull_request_calls
    options = cast(PullRequestOptions, call["options"])
    # The first manifest by path wins, regardless of the scan order.
    assert options.title == "chore: One (workspace)"
    assert options.source_branch == "pixi-update/group/workspace"
    # Labels are merged without a warning.
    assert options.labels == ["dependencies", "pixi", "subproject"]
    warnings = [
        f"The manifests of group `workspace` set different `{key}` values; "
        f"using `{value}` from `pixi.toml`."
        for key, value in (
            ("autoupdate-branch-prefix", "pixi-update"),
            ("autoupdate-commit-message", "chore: One"),
            ("autoupdate-schedule", "monthly"),
        )
    ]
    assert options.body.startswith(
        "> [!WARNING]\n"
        + "\n".join(f"> - {warning}" for warning in warnings)
        + "\n\n## `pixi.toml`"
    )
    for warning in warnings:
        assert task_runs[0].logger.logged(LogLevel.WARNING, warning)


def test_pixi_update_group_is_not_due_on_other_schedules(tmp_path: Path) -> None:
    write_pixi_project(
        tmp_path,
        config='group = "workspace"\nautoupdate-schedule = "monthly"',
    )
    write_pixi_project(
        tmp_path,
        directory="subproject",
        config='group = "workspace"\nautoupdate-schedule = "weekly"',
    )

    task_runs = run_update_tasks(
        tmp_path,
        paths=["pixi.lock", "subproject/pixi.lock"],
        schedule=Schedule.WEEKLY,
    )

    assert task_runs == []


def test_pixi_lockfile_scanner_group_prefers_explicit_settings() -> None:
    repository = RepositoryRef(owner="quantco", name="with-lockfiles", branch="main")
    github_client = FakeGitHubClient(
        files={"quantco/with-lockfiles": ["pixi.lock", "subproject/pixi.lock"]},
        file_contents={
            "pixi.toml": """
            [tool.update]
            group = "workspace"
            """,
            "subproject/pixi.toml": """
            [tool.update]
            group = "workspace"
            autoupdate-branch-prefix = "custom"
            autoupdate-schedule = "weekly"
            autoupdate-pull-request-labels = ["pixi"]
            """,
        },
    )

    result = PixiUpdateUpdater(PixiUpdateOptions()).scanner.scan_all(
        [repository],
        RunContext(
            site_config=SiteConfig(),
            github_client=cast(GitHubClient, github_client),
            logger=RecordingLogger(),
        ),
    )

    # Unset values in the first manifest do not override or conflict with the
    # explicit values of the second one.
    expected = PixiGroup(
        name="workspace",
        branch_prefix="custom",
        commit_message="chore: Update pixi lockfile",
        schedule=Schedule.WEEKLY,
        labels=["pixi"],
        warnings=[],
    )
    (item,) = result.update_items
    assert item.group == expected
    assert [lockfile.path.as_posix() for lockfile in item.lockfiles] == [
        "pixi.lock",
        "subproject/pixi.lock",
    ]


def test_pixi_lockfile_scanner_ignores_never_scheduled_group_members() -> None:
    repository = RepositoryRef(owner="quantco", name="with-lockfiles", branch="main")
    github_client = FakeGitHubClient(
        files={"quantco/with-lockfiles": ["pixi.lock", "subproject/pixi.lock"]},
        file_contents={
            "pixi.toml": """
            [tool.update]
            group = "workspace"
            """,
            "subproject/pixi.toml": """
            [tool.update]
            group = "workspace"
            autoupdate-schedule = "never"
            """,
        },
    )

    result = PixiUpdateUpdater(PixiUpdateOptions()).scanner.scan_all(
        [repository],
        RunContext(
            site_config=SiteConfig(),
            github_client=cast(GitHubClient, github_client),
            logger=RecordingLogger(),
        ),
    )

    assert result.scan_failures == ()
    (item,) = result.update_items
    assert item.lockfiles[0].path.as_posix() == "pixi.lock"
    assert item.group is not None
    assert item.group.warnings == []


def test_pixi_update_extracts_keychain_credentials_before_sandbox(
    monkeypatch: pytest.MonkeyPatch,
    fake_keychain: FakeKeychain,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    write_pixi_project(
        tmp_path,
        channels=["https://conda.example.com/artifactory/api/conda/internal"],
    )
    auth_file_contents: list[dict[str, Any]] = []
    sandbox_calls: list[dict[str, Any]] = []
    requested_accounts = fake_keychain(
        {"conda.example.com": '{"BearerToken": "secret-token"}\n'}
    )

    def fake_sandbox_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        sandbox_calls.append({"command": command, **kwargs})
        auth_file = Path(kwargs["read_paths"][0])
        assert auth_file.exists()
        auth_file_contents.append(json.loads(auth_file.read_text()))
        return ExecOutput(exit_code=0, stdout="{}", stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_sandbox_exec,
    )

    task_run = run_update_task(tmp_path)

    assert task_run.result.result == Status.UP_TO_DATE
    assert requested_accounts == ["conda.example.com"]
    assert auth_file_contents == [
        {"conda.example.com": {"BearerToken": "secret-token"}}
    ]
    cache_dir = _assert_task_cache(sandbox_calls[0])
    assert sandbox_calls[0]["env"] == {
        "RATTLER_AUTH_FILE": str(sandbox_calls[0]["read_paths"][0]),
        "PIXI_CACHE_DIR": str(cache_dir),
        "HOME": os.environ["HOME"],
    }
    assert sandbox_calls[0]["redact"] == ("secret-token",)


def test_pixi_update_reads_keychain_once_for_update_all(
    monkeypatch: pytest.MonkeyPatch,
    fake_keychain: FakeKeychain,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    repository_ref = RepositoryRef(owner="quantco", name="example")
    write_pixi_project(
        tmp_path,
        channels=["https://one.example.com/conda"],
    )
    nested_project = write_pixi_project(
        tmp_path,
        directory="subproject",
        channels=["https://two.example.com/conda"],
    )
    auth_file_contents: list[dict[str, Any]] = []
    sandbox_calls: list[dict[str, Any]] = []
    requested_accounts = fake_keychain(
        {
            "one.example.com": '{"BearerToken": "one.example.com-token"}\n',
            "two.example.com": '{"BearerToken": "two.example.com-token"}\n',
        }
    )

    def fake_sandbox_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        sandbox_calls.append({"command": command, **kwargs})
        auth_file = Path(kwargs["read_paths"][0])
        assert auth_file.exists()
        auth_file_contents.append(json.loads(auth_file.read_text()))
        return ExecOutput(exit_code=0, stdout="{}", stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_sandbox_exec,
    )

    results = _pixi_update_updater().update_all(
        [
            PixiUpdateItem(
                repository_ref=repository_ref,
                lockfiles=[
                    PixiLockfile(
                        path=PurePosixPath("pixi.lock"),
                        manifest=parse_pixi_manifest(
                            (tmp_path / "pixi.toml").read_text()
                        ),
                    )
                ],
            ),
            PixiUpdateItem(
                repository_ref=repository_ref,
                lockfiles=[
                    PixiLockfile(
                        path=PurePosixPath("subproject/pixi.lock"),
                        manifest=parse_pixi_manifest(
                            (nested_project / "pixi.toml").read_text()
                        ),
                    )
                ],
            ),
        ],
        RunContext(
            site_config=SiteConfig(),
            github_client=cast(
                GitHubClient,
                FakeGitHubClient(
                    checkout=RecordingCheckout(tmp_path, repository_ref),
                ),
            ),
            logger=RecordingLogger(),
        ),
    )

    assert [result.result for result in results] == [
        Status.UP_TO_DATE,
        Status.UP_TO_DATE,
    ]
    # The keychain is queried once for both manifests' hosts combined.
    assert requested_accounts == ["one.example.com", "two.example.com"]
    expected_auth_file_contents = {
        "one.example.com": {"BearerToken": "one.example.com-token"},
        "two.example.com": {"BearerToken": "two.example.com-token"},
    }
    assert auth_file_contents == [
        expected_auth_file_contents,
        expected_auth_file_contents,
    ]
    assert len(sandbox_calls) == 2
    assert sandbox_calls[0]["read_paths"] == sandbox_calls[1]["read_paths"]
    assert (
        sandbox_calls[0]["env"]["RATTLER_AUTH_FILE"]
        == sandbox_calls[1]["env"]["RATTLER_AUTH_FILE"]
    )
    assert _assert_task_cache(sandbox_calls[0]) != _assert_task_cache(sandbox_calls[1])
    assert sandbox_calls[0]["redact"] == (
        "one.example.com-token",
        "two.example.com-token",
    )


@pytest.mark.real_pixi_info
def test_pixi_info_parses_json_object(monkeypatch: pytest.MonkeyPatch) -> None:
    pixi_info_commands: list[list[str]] = []

    def fake_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        del kwargs
        pixi_info_commands.append(command)
        return ExecOutput(
            exit_code=0,
            stdout='{"auth_dir": "/auth/credentials.json", "config_locations": []}',
            stderr="",
        )

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_exec_output_silently",
        fake_exec,
    )

    results = _pixi_update_updater().update_all(
        [],
        RunContext(
            site_config=SiteConfig(),
            github_client=cast(GitHubClient, FakeGitHubClient()),
            logger=RecordingLogger(),
        ),
    )

    assert results == []
    assert pixi_info_commands == [["pixi", "info", "--json"]]


@pytest.mark.real_pixi_info
def test_pixi_info_rejects_invalid_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_exec_output_silently",
        lambda command: ExecOutput(exit_code=0, stdout="not json", stderr=""),
    )

    with pytest.raises(ValueError, match="did not return JSON"):
        _pixi_update_updater().update_all(
            [],
            RunContext(
                site_config=SiteConfig(),
                github_client=cast(GitHubClient, FakeGitHubClient()),
                logger=RecordingLogger(),
            ),
        )


@pytest.mark.real_pixi_info
def test_pixi_info_rejects_non_object_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_exec_output_silently",
        lambda command: ExecOutput(exit_code=0, stdout="[1, 2]", stderr=""),
    )

    with pytest.raises(ValueError, match="returned a non-object value"):
        _pixi_update_updater().update_all(
            [],
            RunContext(
                site_config=SiteConfig(),
                github_client=cast(GitHubClient, FakeGitHubClient()),
                logger=RecordingLogger(),
            ),
        )


def test_pixi_update_allows_reading_pixi_config_locations(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    repository_ref = RepositoryRef(owner="quantco", name="example")
    write_pixi_project(tmp_path)
    config_location = tmp_path / ".pixi" / "config.toml"
    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update._pixi_info",
        lambda: {"config_locations": [str(config_location)]},
    )
    sandbox_calls: list[dict[str, Any]] = []

    def fake_sandbox_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        sandbox_calls.append({"command": command, **kwargs})
        return ExecOutput(exit_code=0, stdout="{}", stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_sandbox_exec,
    )

    results = _pixi_update_updater().update_all(
        [
            PixiUpdateItem(
                repository_ref=repository_ref,
                lockfiles=[
                    PixiLockfile(
                        path=PurePosixPath("pixi.lock"),
                        manifest=parse_pixi_manifest(
                            (tmp_path / "pixi.toml").read_text()
                        ),
                    )
                ],
            )
        ],
        RunContext(
            site_config=SiteConfig(),
            github_client=cast(
                GitHubClient,
                FakeGitHubClient(
                    checkout=RecordingCheckout(tmp_path, repository_ref),
                ),
            ),
            logger=RecordingLogger(),
        ),
    )

    assert [result.result for result in results] == [Status.UP_TO_DATE]
    assert sandbox_calls[0]["read_paths"] == (config_location,)


@pytest.mark.parametrize("config_locations", ["not-a-list", [42]])
def test_pixi_update_fails_on_invalid_config_locations(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config_locations: Any,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    repository_ref = RepositoryRef(owner="quantco", name="example")
    write_pixi_project(tmp_path)
    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update._pixi_info",
        lambda: {"config_locations": config_locations},
    )

    with pytest.raises(
        ValueError,
        match="did not return a list of config_locations",
    ):
        _pixi_update_updater().update_all(
            [
                PixiUpdateItem(
                    repository_ref=repository_ref,
                    lockfiles=[
                        PixiLockfile(
                            path=PurePosixPath("pixi.lock"),
                            manifest=parse_pixi_manifest(
                                (tmp_path / "pixi.toml").read_text()
                            ),
                        )
                    ],
                )
            ],
            RunContext(
                site_config=SiteConfig(),
                github_client=cast(GitHubClient, FakeGitHubClient()),
                logger=RecordingLogger(),
            ),
        )


def test_pixi_update_home_fails_with_clear_message(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("HOME", raising=False)
    write_pixi_project(tmp_path)
    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        lambda command, **kwargs: pytest.fail("pixi update should not run"),
    )

    task_run = run_update_task(tmp_path)

    assert task_run.result.result == Status.FAILURE
    assert task_run.result.message == (
        "Pixi update requires the HOME environment variable to be set."
    )


def test_pixi_update_warns_for_missing_keychain_hosts_and_continues(
    monkeypatch: pytest.MonkeyPatch,
    fake_keychain: FakeKeychain,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    repository_ref = RepositoryRef(owner="quantco", name="example")
    write_pixi_project(
        tmp_path,
        channels=[
            "https://conda.example.com/artifactory/api/conda/internal",
            "https://repo.prefix.dev/example",
        ],
    )
    auth_file_contents: list[dict[str, Any]] = []
    sandbox_calls: list[dict[str, Any]] = []
    logger = RecordingLogger()
    fake_keychain({"conda.example.com": '{"BearerToken": "secret-token"}\n'})

    def fake_sandbox_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        sandbox_calls.append({"command": command, **kwargs})
        auth_file_contents.append(json.loads(Path(kwargs["read_paths"][0]).read_text()))
        return ExecOutput(exit_code=0, stdout="{}", stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_sandbox_exec,
    )

    results = _pixi_update_updater().update_all(
        [
            PixiUpdateItem(
                repository_ref=repository_ref,
                lockfiles=[
                    PixiLockfile(
                        path=PurePosixPath("pixi.lock"),
                        manifest=parse_pixi_manifest(
                            (tmp_path / "pixi.toml").read_text()
                        ),
                    )
                ],
            )
        ],
        RunContext(
            site_config=SiteConfig(),
            github_client=cast(
                GitHubClient,
                FakeGitHubClient(
                    checkout=RecordingCheckout(tmp_path, repository_ref),
                ),
            ),
            logger=logger,
        ),
    )

    assert [result.result for result in results] == [Status.UP_TO_DATE]
    assert auth_file_contents == [
        {"conda.example.com": {"BearerToken": "secret-token"}}
    ]
    assert sandbox_calls[0]["read_paths"]
    assert sandbox_calls[0]["redact"] == ("secret-token",)
    assert logger.warnings == [
        "Could not find Pixi auth credentials for repo.prefix.dev; "
        "continuing without them."
    ]


def test_pixi_update_reads_rattler_credentials_file_without_keychain_token(
    monkeypatch: pytest.MonkeyPatch,
    fake_keychain: FakeKeychain,
    pixi_sandbox_paths: dict[str, Path],
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    write_pixi_project(
        tmp_path,
        channels=["https://conda.example.com/artifactory/api/conda/internal"],
    )
    pixi_sandbox_paths["auth"].write_text(
        json.dumps({"conda.example.com": {"BearerToken": "file-token"}})
    )
    sandbox_calls: list[dict[str, Any]] = []
    fake_keychain({})

    def fake_sandbox_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        sandbox_calls.append({"command": command, **kwargs})
        return ExecOutput(exit_code=0, stdout="{}", stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_sandbox_exec,
    )

    task_run = run_update_task(tmp_path)

    assert task_run.result.result == Status.UP_TO_DATE
    cache_dir = _assert_task_cache(sandbox_calls[0])
    assert sandbox_calls[0]["env"] == {
        "RATTLER_AUTH_FILE": str(pixi_sandbox_paths["auth"]),
        "PIXI_CACHE_DIR": str(cache_dir),
        "HOME": os.environ["HOME"],
    }
    assert sandbox_calls[0]["read_paths"] == (pixi_sandbox_paths["auth"],)
    assert sandbox_calls[0]["redact"] == ()
    assert task_run.logger.logged(
        LogLevel.DEBUG,
        f"Using rattler credentials file for Pixi auth: {pixi_sandbox_paths['auth']}.",
    )


@pytest.mark.parametrize(
    "host",
    [
        "prefix.dev",
        "repo.wildcard-prefix.dev",
        "otherhost.com",
        "conda.anaconda.org",
    ],
)
def test_pixi_update_accepts_supported_rattler_credentials_file_shapes(
    host: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    auth_file = (tmp_path / "credentials.json").resolve()
    auth_file.write_text(
        json.dumps(
            {
                "prefix.dev": {
                    "BearerToken": "your_token",
                },
                "*.wildcard-prefix.dev": {
                    "BearerToken": "your_wildcard_token",
                },
                "otherhost.com": {
                    "BasicHTTP": {
                        "username": "your_username",
                        "password": "your_password",
                    },
                },
                "conda.anaconda.org": {
                    "CondaToken": "your_token",
                },
            }
        )
    )
    logger = RecordingLogger()

    auth = pixi_auth.prepare_sandbox_auth(
        [host],
        logger,
        tempdir=tmp_path,
        pixi_info={"auth_dir": str(auth_file)},
    )

    assert auth == pixi_auth.SandboxAuth(
        credential_read_paths=(auth_file,),
        credential_env={"RATTLER_AUTH_FILE": str(auth_file)},
    )
    assert logger.warnings == []


def test_parse_manifest_reads_table_channels(
    monkeypatch: pytest.MonkeyPatch,
    fake_keychain: FakeKeychain,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    repository_ref = RepositoryRef(owner="quantco", name="example")
    manifest = parse_pixi_manifest(
        """
        [workspace]
        platforms = ["linux-64"]
        channels = [
          { channel = "https://conda.example.com/artifactory/api/conda/internal", exclude-newer = "0d" },
          { priority = 1 },
          "conda-forge",
        ]

        [feature.cuda]
        channels = [
          "https://cuda.prefix.dev/channel",
          "https://conda.example.com/artifactory/api/conda/duplicate",
        ]

        [feature.docs]
        channels = ["https://docs.prefix.dev/channel"]

        [package]
        name = "example"
        version = "0.1.0"

        [package.build]
        backend = { name = "pixi-build-python", version = "0.*" }
        channels = ["https://build.prefix.dev/channel"]
        """
    )
    requested_accounts = fake_keychain({})
    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        lambda command, **kwargs: ExecOutput(exit_code=0, stdout="{}", stderr=""),
    )

    _pixi_update_updater().update_all(
        [
            PixiUpdateItem(
                repository_ref=repository_ref,
                lockfiles=[
                    PixiLockfile(path=PurePosixPath("pixi.lock"), manifest=manifest)
                ],
            )
        ],
        RunContext(
            site_config=SiteConfig(),
            github_client=cast(
                GitHubClient,
                FakeGitHubClient(
                    checkout=RecordingCheckout(tmp_path, repository_ref),
                ),
            ),
            logger=RecordingLogger(),
        ),
    )

    # The keychain fake records every candidate account (host plus wildcard
    # fallbacks); the exact entries are the manifest's channel hosts, deduplicated.
    assert [
        account for account in requested_accounts if not account.startswith("*.")
    ] == [
        "conda.example.com",
        "cuda.prefix.dev",
        "docs.prefix.dev",
        "build.prefix.dev",
    ]


def test_pixi_update_updater_requires_prepared_auth_for_tasks(
    tmp_path: Path,
) -> None:
    repository_ref = RepositoryRef(owner="quantco", name="example")
    write_pixi_project(tmp_path)

    with pytest.raises(RuntimeError, match="auth has not been prepared"):
        _pixi_update_updater().make_task(
            PixiUpdateItem(
                repository_ref=repository_ref,
                lockfiles=[
                    PixiLockfile(
                        path=PurePosixPath("pixi.lock"),
                        manifest=parse_pixi_manifest(
                            (tmp_path / "pixi.toml").read_text()
                        ),
                    )
                ],
            ),
            RecordingCheckout(tmp_path, repository_ref),
            RunContext(
                site_config=SiteConfig(),
                github_client=cast(GitHubClient, FakeGitHubClient()),
                logger=RecordingLogger(),
            ),
        )


def test_pixi_update_warns_and_continues_without_auth_credentials(
    monkeypatch: pytest.MonkeyPatch,
    fake_keychain: FakeKeychain,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    write_pixi_project(
        tmp_path,
        channels=["https://conda.example.com/artifactory/api/conda/internal"],
    )

    fake_keychain({})
    sandbox_calls: list[dict[str, Any]] = []

    def fake_sandbox_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        sandbox_calls.append({"command": command, **kwargs})
        return ExecOutput(exit_code=0, stdout="{}", stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_sandbox_exec,
    )

    task_run = run_update_task(tmp_path)

    assert task_run.result.result == Status.UP_TO_DATE
    _assert_task_cache(sandbox_calls[0])
    assert "RATTLER_AUTH_FILE" not in sandbox_calls[0]["env"]
    assert sandbox_calls[0]["read_paths"] == ()
    assert task_run.logger.logged(
        LogLevel.DEBUG, "No rattler credentials file found at "
    )
    assert task_run.logger.logged(
        LogLevel.WARNING, "Could not find Pixi auth credentials for conda.example.com"
    )


def test_pixi_update_forwards_ssl_cert_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    write_pixi_project(tmp_path)
    cert_target = tmp_path / "ca-bundle.pem"
    cert_target.write_text("certificate")
    cert_link = tmp_path / "cert-link.pem"
    cert_link.symlink_to(cert_target)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert_link))
    sandbox_calls: list[dict[str, Any]] = []

    def fake_sandbox_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        sandbox_calls.append({"command": command, **kwargs})
        return ExecOutput(exit_code=0, stdout="{}", stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_sandbox_exec,
    )

    task_run = run_update_task(tmp_path)

    assert task_run.result.result == Status.UP_TO_DATE
    assert sandbox_calls[0]["env"]["SSL_CERT_FILE"] == str(cert_link)
    assert cert_link in sandbox_calls[0]["read_paths"]
    assert cert_target in sandbox_calls[0]["read_paths"]


def test_pixi_update_sandbox_paths_skip_linux_paths_on_macos(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    write_pixi_project(tmp_path)
    sandbox_calls: list[dict[str, Any]] = []

    def fake_sandbox_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        sandbox_calls.append({"command": command, **kwargs})
        return ExecOutput(exit_code=0, stdout="{}", stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_sandbox_exec,
    )

    run_update_task(tmp_path)

    cache_dir = Path(sandbox_calls[0]["env"]["PIXI_CACHE_DIR"])
    assert sandbox_calls[0]["read_exec_paths"] == (
        cache_dir,
        Path("/bin"),
        Path("/usr/bin"),
    )
    assert sandbox_calls[0]["read_paths"] == ()


def test_pixi_update_sandbox_paths_include_linux_paths_on_linux(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    write_pixi_project(tmp_path)
    sandbox_calls: list[dict[str, Any]] = []

    def fake_sandbox_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        sandbox_calls.append({"command": command, **kwargs})
        return ExecOutput(exit_code=0, stdout="{}", stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_sandbox_exec,
    )

    run_update_task(tmp_path)

    cache_dir = Path(sandbox_calls[0]["env"]["PIXI_CACHE_DIR"])
    assert sandbox_calls[0]["read_exec_paths"] == (
        cache_dir,
        Path("/bin"),
        Path("/usr/bin"),
        Path("/lib"),
        Path("/lib64"),
        Path("/usr/lib"),
        Path("/usr/lib64"),
    )
    assert sandbox_calls[0]["read_paths"] == (
        Path("/etc/ld.so.cache"),
        Path("/etc/resolv.conf"),
        Path("/etc/hosts"),
        Path("/dev/urandom"),
        Path("/dev/random"),
        Path("/etc/ssl"),
        Path("/etc/pki"),
        Path("/var/lib/ca-certificates"),
        Path("/etc/ca-certificates"),
    )
    assert Path("/dev/null") in sandbox_calls[0]["read_write_paths"]


def test_pixi_update_sandbox_paths_fail_on_unknown_platform(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "freebsd")
    write_pixi_project(tmp_path)

    task_run = run_update_task(tmp_path)

    assert task_run.result.result == Status.FAILURE
    assert task_run.result.message == (
        "Pixi update sandboxing is not supported on 'freebsd'."
    )


def test_pixi_update_creates_root_pull_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    write_pixi_project(
        tmp_path,
        config='autoupdate-commit-message = "chore: Bump pixi lock"',
    )

    def fake_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        del kwargs
        return ExecOutput(exit_code=0, stdout='{"changed": true}', stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_exec,
    )
    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_exec_output_silently",
        lambda command, **kwargs: ExecOutput(
            exit_code=0, stdout="### Updated packages\n", stderr=""
        ),
    )

    task_run = run_update_task(tmp_path)

    assert task_run.result.result == Status.UPDATED
    assert task_run.github_client.pull_request_calls[0]["options"].title == (
        "chore: Bump pixi lock"
    )


def test_pixi_update_truncates_oversized_pull_request_body(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    write_pixi_project(tmp_path)
    updates = "### Updated packages\n" + ("a" * MAX_PULL_REQUEST_BODY_LENGTH)

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        lambda command, **kwargs: ExecOutput(
            exit_code=0, stdout='{"changed": true}', stderr=""
        ),
    )
    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_exec_output_silently",
        lambda command, **kwargs: ExecOutput(exit_code=0, stdout=updates, stderr=""),
    )

    task_run = run_update_task(tmp_path)

    options = cast(
        PullRequestOptions,
        task_run.github_client.pull_request_calls[0]["options"],
    )
    assert options.body.startswith("> [!WARNING]")
    assert len(options.body) <= MAX_PULL_REQUEST_BODY_LENGTH
    assert options.body.endswith("*... (truncated)*")


def test_pixi_update_skips_when_pull_request_was_not_created(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    write_pixi_project(tmp_path)

    def fake_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        del kwargs
        return ExecOutput(exit_code=0, stdout='{"changed": true}', stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_exec,
    )
    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_exec_output_silently",
        lambda command, **kwargs: ExecOutput(
            exit_code=0, stdout="### Updated packages\n", stderr=""
        ),
    )

    task_run = run_update_task(
        tmp_path, github_client=FakeGitHubClient(pr_opened=False)
    )

    assert task_run.result.result == Status.SKIPPED
    assert task_run.checkout.added_paths == ["pixi.lock"]


def test_pixi_update_returns_up_to_date_without_pull_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    write_pixi_project(tmp_path)
    command_calls: list[list[str]] = []
    workspaces: list[Path] = []

    def fake_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        command_calls.append(command)
        workspaces.append(kwargs["cwd"])
        return ExecOutput(exit_code=0, stdout="{}", stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_exec,
    )

    task_run = run_update_task(tmp_path)

    assert task_run.result.result == Status.UP_TO_DATE
    assert command_calls == [
        [
            "pixi",
            "update",
            "--no-progress",
            "--json",
            "--no-install",
            "--manifest-path",
            str(workspaces[0] / "pixi.toml"),
        ]
    ]
    assert not workspaces[0].is_relative_to(tmp_path)
    assert not workspaces[0].exists()
    assert task_run.checkout.added_paths == []
    assert task_run.github_client.pull_request_calls == []


def test_pixi_update_fails_when_pixi_update_command_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    write_pixi_project(tmp_path)

    def fake_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        del kwargs
        output = ExecOutput(exit_code=1, stdout="", stderr="something went wrong")
        raise CommandError("pixi update failed", output)

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_exec,
    )

    task_run = run_update_task(tmp_path)

    assert task_run.result.result == Status.FAILURE
    assert task_run.result.message == "pixi update failed"
    assert task_run.logger.errors == [
        "[quantco/example@main pixi.lock] failure: pixi update failed"
    ]
    assert task_run.checkout.added_paths == []
    assert task_run.github_client.pull_request_calls == []


def test_pixi_update_includes_default_environment_when_not_declared(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    write_pixi_project(
        tmp_path,
        config='ignore-environments = ["docs"]',
        environments=["docs", "lint"],
    )
    pixi_command: list[str] | None = None

    def fake_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        nonlocal pixi_command
        del kwargs
        pixi_command = command
        return ExecOutput(exit_code=0, stdout="{}", stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_exec,
    )

    task_run = run_update_task(tmp_path)

    assert task_run.result.result == Status.UP_TO_DATE
    assert pixi_command is not None
    assert pixi_command[-4:] == ["-e", "default", "-e", "lint"]


def test_pixi_update_passes_table_platforms_by_name(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "pixi.toml").write_text(
        """
        [workspace]
        platforms = [
          { name = "osx-arm64-macos13", subdir = "osx-arm64", macos = "13.3" },
          "linux-64",
          "win-64",
        ]

        [tool.update]
        ignore-platforms = ["win-64"]
        """
    )
    (tmp_path / "pixi.lock").write_text("")
    pixi_command: list[str] | None = None

    def fake_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        nonlocal pixi_command
        del kwargs
        pixi_command = command
        return ExecOutput(exit_code=0, stdout="{}", stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_exec,
    )

    task_run = run_update_task(tmp_path)

    assert task_run.result.result == Status.UP_TO_DATE
    assert pixi_command is not None
    assert pixi_command[-4:] == ["-p", "osx-arm64-macos13", "-p", "linux-64"]


def test_pixi_update_rejects_platform_ignores_without_platform_section(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "pixi.toml").write_text(
        """
        [tool.update]
        ignore-platforms = ["win-64"]
        """
    )
    (tmp_path / "pixi.lock").write_text("")
    command_calls: list[list[str]] = []
    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        lambda command, **kwargs: command_calls.append(command),
    )

    task_run = run_update_task(tmp_path)

    assert task_run.result.result == Status.FAILURE
    assert task_run.result.message is not None
    assert "either [project] or [workspace]" in task_run.result.message
    assert command_calls == []


def test_pixi_update_transfers_only_lockfile_from_checkout_copy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    project = write_pixi_project(tmp_path, directory="subproject")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n")
    before = _snapshot(tmp_path)

    def fake_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        del command
        workspace_project = Path(kwargs["cwd"])
        workspace = workspace_project.parent
        (workspace / ".git" / "config").write_text("[core]\n\tbare = true\n")
        (workspace / ".gitattributes").write_text("* text\n")
        (workspace_project / "pixi.toml").write_text("changed")
        (workspace_project / "pixi.lock").write_text("version: 6\n")
        return ExecOutput(exit_code=0, stdout='{"changed": true}', stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_exec,
    )
    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_exec_output_silently",
        lambda command, **kwargs: ExecOutput(exit_code=0, stdout="", stderr=""),
    )

    task_run = run_update_task(tmp_path, path="subproject/pixi.lock")

    assert task_run.result.result == Status.UPDATED
    assert (project / "pixi.lock").read_text() == "version: 6\n"
    after = _snapshot(tmp_path)
    assert after.pop("subproject/pixi.lock") == b"version: 6\n"
    assert before.pop("subproject/pixi.lock") == b""
    assert after == before


def test_pixi_update_fails_without_usable_lockfile_in_checkout_copy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    write_pixi_project(tmp_path)
    (tmp_path / "pixi.lock").write_text("original")
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.write_text("outside")

    def fake_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        del command
        lockfile = Path(kwargs["cwd"]) / "pixi.lock"
        lockfile.unlink()
        lockfile.symlink_to(outside)
        return ExecOutput(exit_code=0, stdout='{"changed": true}', stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_exec,
    )

    task_run = run_update_task(tmp_path)

    assert task_run.result.result == Status.FAILURE
    assert task_run.result.message is not None
    assert task_run.result.message.startswith(
        "pixi update did not produce a usable lockfile: pixi.lock "
    )
    assert (tmp_path / "pixi.lock").read_text() == "original"
    assert task_run.checkout.added_paths == []
    assert task_run.github_client.pull_request_calls == []


@pytest.mark.parametrize("lockfile_directory", ["subproject", "nested/subproject"])
def test_pixi_update_rejects_symlinked_lockfile_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    lockfile_directory: str,
) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    # Only the first component is a symlink; the rest are real directories.
    symlink, _, rest = lockfile_directory.partition("/")
    outside = tmp_path / "outside"
    project = write_pixi_project(outside, directory=rest or ".")
    (project / "pixi.lock").write_text("outside")
    (checkout / symlink).symlink_to(outside)
    command_calls: list[list[str]] = []

    def fake_exec(command: list[str], **kwargs: Any) -> ExecOutput:
        del kwargs
        command_calls.append(command)
        return ExecOutput(exit_code=0, stdout='{"changed": true}', stderr="")

    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        fake_exec,
    )

    task_run = run_update_task(checkout, path=f"{lockfile_directory}/pixi.lock")

    assert task_run.result.result == Status.FAILURE
    assert task_run.result.message is not None
    assert task_run.result.message == (
        f"{lockfile_directory} must not be a symlink or inside a symlinked directory."
    )
    assert command_calls == []
    assert (project / "pixi.lock").read_text() == "outside"
    assert task_run.checkout.added_paths == []


def test_checkout_copy_preserves_layout_and_git_directory(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    (checkout / ".git" / "refs").mkdir(parents=True)
    (checkout / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (checkout / "shared").mkdir()
    (checkout / "shared" / "pyproject.toml").write_text("[project]\n")
    (checkout / "project").mkdir()
    (checkout / "project" / "pixi.toml").write_text("[workspace]\n")

    with checkout_copy(checkout) as copy:
        assert copy.name == "checkout"
        assert not copy.is_relative_to(checkout)
        assert _snapshot(copy) == _snapshot(checkout)
        (copy / "project" / "pixi.toml").write_text("changed")

    assert not copy.exists()
    assert (checkout / "project" / "pixi.toml").read_text() == "[workspace]\n"


def test_checkout_copy_keeps_symlinks_as_symlinks(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("secret")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "file-link").symlink_to(outside / "secret")
    (checkout / "directory-link").symlink_to(outside)
    (checkout / "relative-link").symlink_to("file-link")

    with checkout_copy(checkout) as copy:
        for name in ("file-link", "directory-link", "relative-link"):
            assert (copy / name).is_symlink()
            assert (copy / name).readlink() == (checkout / name).readlink()
        assert not any(
            path.is_file() and not path.is_symlink() for path in copy.rglob("*")
        )


def test_checkout_copy_is_removed_after_permissions_were_revoked(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.write_text("outside")
    outside.chmod(0o600)
    checkout = tmp_path / "checkout"
    checkout.mkdir()

    with checkout_copy(checkout) as copy:
        locked = copy / "locked"
        (locked / "nested").mkdir(parents=True)
        (locked / "nested" / "file").write_text("content")
        (locked / "link").symlink_to(outside)
        (locked / "nested").chmod(0o000)
        locked.chmod(0o000)
        copy.chmod(0o500)

    assert not copy.parent.exists()
    assert stat.S_IMODE(outside.stat().st_mode) == 0o600


def test_copy_back_lockfile_replaces_destination(tmp_path: Path) -> None:
    copy = tmp_path / "copy"
    (copy / "project").mkdir(parents=True)
    (copy / "project" / "pixi.lock").write_text("new")
    destination = tmp_path / "checkout" / "project" / "pixi.lock"
    destination.parent.mkdir(parents=True)
    destination.write_text("old")

    copy_back_lockfile(copy, Path("project/pixi.lock"), destination)

    assert destination.read_text() == "new"
    assert os.listdir(destination.parent) == ["pixi.lock"]
    assert (copy / "project" / "pixi.lock").read_text() == "new"


def test_copy_back_lockfile_replaces_symlinked_destination(tmp_path: Path) -> None:
    copy = tmp_path / "copy"
    copy.mkdir()
    (copy / "pixi.lock").write_text("new")
    outside = tmp_path / "outside"
    outside.write_text("outside")
    destination = tmp_path / "checkout" / "pixi.lock"
    destination.parent.mkdir()
    destination.symlink_to(outside)

    copy_back_lockfile(copy, Path("pixi.lock"), destination)

    assert not destination.is_symlink()
    assert destination.read_text() == "new"
    assert outside.read_text() == "outside"


@pytest.mark.parametrize(
    ("lockfile", "message"),
    [
        ("missing", "pixi.lock could not be opened: "),
        ("symlink", "pixi.lock could not be opened: "),
        ("fifo", "pixi.lock is not a regular file."),
        ("directory", "pixi.lock is not a regular file."),
        ("hardlink", "pixi.lock is not a regular file."),
        ("oversized", "pixi.lock exceeds the maximum size of 16 bytes."),
    ],
)
def test_copy_back_lockfile_rejects_unusable_lockfile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    lockfile: str,
    message: str,
) -> None:
    monkeypatch.setattr(checkout_copy_module, "MAX_LOCKFILE_SIZE_BYTES", 16)
    outside = tmp_path / "outside"
    outside.write_text("outside")
    copy = tmp_path / "copy"
    copy.mkdir()
    source = copy / "pixi.lock"
    match lockfile:
        case "symlink":
            source.symlink_to(outside)
        case "fifo":
            os.mkfifo(source)
        case "directory":
            source.mkdir()
        case "hardlink":
            source.hardlink_to(outside)
        case "oversized":
            source.write_text("x" * 17)
    destination = tmp_path / "checkout" / "pixi.lock"
    destination.parent.mkdir()
    destination.write_text("original")

    with pytest.raises(LockfileCopyError) as error:
        copy_back_lockfile(copy, Path("pixi.lock"), destination)

    assert str(error.value).startswith(message)
    assert destination.read_text() == "original"
    assert os.listdir(destination.parent) == ["pixi.lock"]
    assert outside.read_text() == "outside"


@pytest.mark.parametrize("swapped", ["copy", "copy/project"])
def test_copy_back_lockfile_rejects_symlinked_directory(
    tmp_path: Path,
    swapped: str,
) -> None:
    outside = tmp_path / "outside"
    (outside / "project").mkdir(parents=True)
    (outside / "pixi.lock").write_text("outside")
    (outside / "project" / "pixi.lock").write_text("outside")
    copy = tmp_path / "copy"
    (copy / "project").mkdir(parents=True)
    (copy / "project" / "pixi.lock").write_text("new")
    # The sandbox can replace its writable working directory with a symlink.
    (tmp_path / swapped).rename(tmp_path / "moved")
    (tmp_path / swapped).symlink_to(outside)
    destination = tmp_path / "checkout" / "project" / "pixi.lock"
    destination.parent.mkdir(parents=True)
    destination.write_text("original")

    with pytest.raises(LockfileCopyError) as error:
        copy_back_lockfile(copy, Path("project/pixi.lock"), destination)

    assert str(error.value).startswith("project/pixi.lock could not be opened: ")
    assert destination.read_text() == "original"


def test_pixi_lockfile_scanner_emits_item_for_each_lockfile() -> None:
    repository = RepositoryRef(owner="quantco", name="with-lockfiles", branch="main")
    logger = RecordingLogger()

    items = _pixi_update_updater().scanner.scan_all(
        [repository],
        RunContext(
            site_config=SiteConfig(),
            github_client=cast(
                GitHubClient,
                FakeGitHubClient(
                    files={
                        "quantco/with-lockfiles": [
                            "pixi.lock",
                            "subproject/pixi.lock",
                        ],
                    },
                    file_contents={
                        "pixi.toml": """
                        [project]
                        platforms = ["linux-64"]
                        """,
                        "subproject/pixi.toml": """
                        [project]
                        platforms = ["osx-arm64"]

                        [tool.update]
                        autoupdate-commit-message = "chore: Bump nested lock"
                        """,
                    },
                ),
            ),
            logger=logger,
        ),
    )

    assert [
        (item.repository_ref, item.lockfiles[0].path.as_posix())
        for item in items.update_items
    ] == [
        (repository, "pixi.lock"),
        (repository, "subproject/pixi.lock"),
    ]
    assert items.update_items[1].lockfiles[
        0
    ].manifest.tool.update.autoupdate_commit_message == ("chore: Bump nested lock")
    assert logger.logged(LogLevel.INFO, "Generated 2 update items.")


def test_pixi_lockfile_scanner_returns_no_items_without_lockfiles() -> None:
    repository = RepositoryRef(owner="quantco", name="without-lockfiles", branch="main")
    logger = RecordingLogger()

    items = _pixi_update_updater().scanner.scan_all(
        [repository],
        RunContext(
            site_config=SiteConfig(),
            github_client=cast(
                GitHubClient,
                FakeGitHubClient(files={"quantco/without-lockfiles": []}),
            ),
            logger=logger,
        ),
    )

    assert items.update_items == ()
    assert logger.logged(LogLevel.INFO, "Generated 0 update items.")


def test_pixi_lockfile_scanner_filters_schedule_mismatches() -> None:
    repository = RepositoryRef(owner="quantco", name="with-lockfiles", branch="main")
    logger = RecordingLogger()
    github_client = FakeGitHubClient(
        files={
            "quantco/with-lockfiles": [
                "pixi.lock",
                "subproject/pixi.lock",
            ],
        },
        file_contents={
            "pixi.toml": """
            [tool.update]
            autoupdate-schedule = "monthly"
            """,
            "subproject/pixi.toml": """
            [tool.update]
            autoupdate-schedule = "weekly"
            """,
        },
    )

    items = PixiUpdateUpdater(
        PixiUpdateOptions(schedule=Schedule.WEEKLY)
    ).scanner.scan_all(
        [repository],
        RunContext(
            site_config=SiteConfig(),
            github_client=cast(GitHubClient, github_client),
            logger=logger,
        ),
    )

    assert [
        (item.repository_ref, item.lockfiles[0].path.as_posix())
        for item in items.update_items
    ] == [(repository, "subproject/pixi.lock")]
    assert items.update_items[0].lockfiles[
        0
    ].manifest.tool.update.autoupdate_schedule == (Schedule.WEEKLY)
    assert github_client.file_content_calls == [
        (repository, "pixi.toml"),
        (repository, "subproject/pixi.toml"),
    ]
    assert logger.logged(
        LogLevel.DEBUG,
        "[quantco/with-lockfiles@main] Skipping pixi.lock: configured schedule "
        "is monthly; current scheduled run is weekly.",
    )


def test_pixi_lockfile_scanner_skips_never_without_schedule_filter() -> None:
    repository = RepositoryRef(owner="quantco", name="with-lockfiles", branch="main")
    logger = RecordingLogger()
    github_client = FakeGitHubClient(
        files={
            "quantco/with-lockfiles": [
                "pixi.lock",
                "subproject/pixi.lock",
            ],
        },
        file_contents={
            "pixi.toml": """
            [tool.update]
            autoupdate-schedule = "never"
            """,
            "subproject/pixi.toml": """
            [tool.update]
            autoupdate-schedule = "weekly"
            """,
        },
    )

    items = PixiUpdateUpdater(PixiUpdateOptions()).scanner.scan_all(
        [repository],
        RunContext(
            site_config=SiteConfig(),
            github_client=cast(GitHubClient, github_client),
            logger=logger,
        ),
    )

    assert [
        (item.repository_ref, item.lockfiles[0].path.as_posix())
        for item in items.update_items
    ] == [(repository, "subproject/pixi.lock")]
    assert logger.logged(
        LogLevel.DEBUG,
        "[quantco/with-lockfiles@main] Skipping pixi.lock: configured schedule "
        "is never.",
    )


def test_pixi_lockfile_scanner_skips_missing_manifest() -> None:
    repository = RepositoryRef(owner="quantco", name="with-lockfile", branch="main")
    logger = RecordingLogger()
    github_client = FakeGitHubClient(
        files={"quantco/with-lockfile": ["pixi.lock"]},
    )

    items = _pixi_update_updater().scanner.scan_all(
        [repository],
        RunContext(
            site_config=SiteConfig(),
            github_client=cast(GitHubClient, github_client),
            logger=logger,
        ),
    )

    assert items.update_items == ()
    assert logger.logged(
        LogLevel.DEBUG,
        "[quantco/with-lockfile@main] Skipping pixi.lock: no pixi.toml found.",
    )


def test_pixi_lockfile_scanner_skips_invalid_manifest() -> None:
    repository = RepositoryRef(owner="quantco", name="with-lockfile", branch="main")
    logger = RecordingLogger()
    github_client = FakeGitHubClient(
        files={"quantco/with-lockfile": ["pixi.lock"]},
        file_contents={
            "pixi.toml": """
            [tool.update]
            unknown = "field"
            """,
        },
    )

    items = _pixi_update_updater().scanner.scan_all(
        [repository],
        RunContext(
            site_config=SiteConfig(),
            github_client=cast(GitHubClient, github_client),
            logger=logger,
        ),
    )

    assert items.update_items == ()
    assert github_client.file_content_calls == [(repository, "pixi.toml")]
    assert logger.logged(
        LogLevel.ERROR,
        "[quantco/with-lockfile@main] Skipping pixi.lock: could not parse pixi manifest:",
    )


def test_pixi_update_updater_does_not_read_remote_manifest_without_schedule(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repository_ref = RepositoryRef(owner="quantco", name="example")
    write_pixi_project(tmp_path)
    github_client = FakeGitHubClient(
        checkout=RecordingCheckout(tmp_path, repository_ref),
    )
    monkeypatch.setattr(
        "quant_ranger._impl.updaters._pixi_update._update.get_sandboxed_exec_output_silently",
        lambda command, **kwargs: ExecOutput(exit_code=0, stdout="{}", stderr=""),
    )

    results = _pixi_update_updater().update_all(
        [
            PixiUpdateItem(
                repository_ref=repository_ref,
                lockfiles=[
                    PixiLockfile(
                        path=PurePosixPath("pixi.lock"),
                        manifest=parse_pixi_manifest(
                            (tmp_path / "pixi.toml").read_text()
                        ),
                    )
                ],
            )
        ],
        RunContext(
            site_config=SiteConfig(),
            github_client=cast(GitHubClient, github_client),
            logger=RecordingLogger(),
        ),
    )

    assert [result.result for result in results] == [Status.UP_TO_DATE]
    assert github_client.file_content_calls == []
    assert github_client.clone_calls == [repository_ref]


def write_pixi_project(
    tmp_path: Path,
    *,
    directory: str = ".",
    config: str = "",
    channels: list[str] | None = None,
    environments: list[str] | None = None,
    platforms: list[str] | None = None,
) -> Path:
    project = tmp_path if directory == "." else tmp_path / directory
    project.mkdir(parents=True, exist_ok=True)
    channels = channels or []
    environments = environments or []
    platforms = platforms or ["linux-64"]

    channel_list = ", ".join(f'"{channel}"' for channel in channels)
    channel_line = f"channels = [{channel_list}]" if channels else ""
    environment_sections = "\n".join(
        f"[environments.{environment}]\n" for environment in environments
    )
    platform_list = ", ".join(f'"{platform}"' for platform in platforms)
    (project / "pixi.toml").write_text(
        f"""
        [project]
        platforms = [{platform_list}]
        {channel_line}

        [tool.update]
        {config.strip()}

        {environment_sections}
        """
    )
    (project / "pixi.lock").write_text("")
    return project


def run_update_tasks(
    tmp_path: Path,
    *,
    paths: list[str],
    github_client: FakeGitHubClient | None = None,
    schedule: Schedule | None = None,
) -> list[TaskRun]:
    """Scan the given lockfiles in `tmp_path` and update them in one run."""
    repository_ref = RepositoryRef(owner="quantco", name="example", branch="main")
    checkout = RecordingCheckout(tmp_path, repository_ref)
    github_client = github_client or FakeGitHubClient()
    github_client.files = {"quantco/example": paths}
    github_client.file_contents = {
        (PurePosixPath(path).parent / "pixi.toml").as_posix(): (
            tmp_path / Path(path).parent / "pixi.toml"
        ).read_text()
        for path in paths
    }
    github_client.checkout = checkout
    logger = RecordingLogger()
    context = RunContext(
        site_config=SiteConfig(),
        github_client=cast(GitHubClient, github_client),
        logger=logger,
    )

    updater = PixiUpdateUpdater(PixiUpdateOptions(schedule=schedule))
    update_items = updater.scanner.scan_repository(repository_ref, context)
    results = updater.update_all(update_items, context)
    return [TaskRun(result, checkout, github_client, logger) for result in results]


def _assert_task_cache(call: dict[str, Any]) -> Path:
    cache_dir = Path(call["env"]["PIXI_CACHE_DIR"])

    assert call["timeout"] == PIXI_UPDATE_TIMEOUT_SECONDS
    assert call["env"]["HOME"] == os.environ["HOME"]
    assert call["read_exec_paths"] == (
        cache_dir,
        *pixi_update.MACOS_SANDBOX_PATHS.read_exec_paths,
    )
    assert cache_dir in call["read_write_paths"]
    return cache_dir


def _assert_runs_in_checkout_copy(call: dict[str, Any], checkout: Path) -> Path:
    """Assert that the sandboxed call only refers to a copy of `checkout`."""
    checkout = checkout.resolve()
    cwd = Path(call["cwd"])
    sandbox_paths = [
        cwd,
        *(Path(argument) for argument in call["command"] if "/" in argument),
        *call["read_paths"],
        *call["read_exec_paths"],
        *call["read_write_paths"],
    ]
    for path in sandbox_paths:
        path = Path(path).resolve()
        assert not path.is_relative_to(checkout)
        assert not checkout.is_relative_to(path)
    assert cwd in call["read_write_paths"]
    return cwd


def _snapshot(root: Path) -> dict[str, bytes | str]:
    """Map every path below `root` to its file content or symlink target."""
    snapshot: dict[str, bytes | str] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            snapshot[relative] = f"symlink:{path.readlink()}"
        elif path.is_dir():
            snapshot[relative] = "directory"
        else:
            snapshot[relative] = path.read_bytes()
    return snapshot


@dataclass
class TaskRun:
    result: UpdateResult
    checkout: RecordingCheckout
    github_client: FakeGitHubClient
    logger: RecordingLogger


def run_update_task(
    tmp_path: Path,
    *,
    path: str = "pixi.lock",
    branch: str | None = "main",
    publish_changes: bool = True,
    schedule: Schedule | None = None,
    github_client: FakeGitHubClient | None = None,
) -> TaskRun:
    repository_ref = RepositoryRef(owner="quantco", name="example", branch=branch)
    checkout = RecordingCheckout(tmp_path, repository_ref)
    github_client = github_client or FakeGitHubClient()
    github_client.publish_changes = publish_changes
    github_client.checkout = checkout
    logger = RecordingLogger()
    manifest_path = tmp_path / Path(path).parent / "pixi.toml"
    manifest = parse_pixi_manifest(manifest_path.read_text())

    results = PixiUpdateUpdater(PixiUpdateOptions(schedule=schedule)).update_all(
        [
            PixiUpdateItem(
                repository_ref=repository_ref,
                lockfiles=[PixiLockfile(path=PurePosixPath(path), manifest=manifest)],
            )
        ],
        RunContext(
            site_config=SiteConfig(),
            github_client=cast(GitHubClient, github_client),
            logger=logger,
        ),
    )
    (result,) = results
    return TaskRun(result, checkout, github_client, logger)
