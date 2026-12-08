import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Self

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from quant_ranger._impl.git import RepositoryCheckout
from quant_ranger._impl.runtime import RunContext

_TEMPLATE_REPOSITORY_PATTERN = re.compile(r"^[^/\s]+/[^/\s]+/[^/\s]+$")
_REPOSITORY_PATTERN = re.compile(r"^[^/\s]+/[^/\s]+$")
# The name of the `copier-migration` updater; importing it here would be circular.
_COPIER_MIGRATION_UPDATER = "copier-migration"


def _normalize_template_repositories(
    templates: Iterable[str],
    *,
    description: str,
) -> frozenset[str]:
    normalized = frozenset(template.lower() for template in templates)
    for template in sorted(normalized):
        if _TEMPLATE_REPOSITORY_PATTERN.fullmatch(template) is None:
            raise ValueError(
                f"Invalid {description} {template!r}: expected 'host/owner/name'."
            )
    return normalized


def _normalize_ignored_repositories(
    repositories: Mapping[str, str],
    *,
    description: str,
) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for repository, reason in repositories.items():
        key = repository.lower()
        if _REPOSITORY_PATTERN.fullmatch(key) is None:
            raise ValueError(
                f"Invalid {description} {repository!r}: expected 'owner/name'."
            )
        if key in normalized:
            raise ValueError(
                f"Invalid {description} {repository!r}: listed more than once."
            )
        if not reason.strip():
            raise ValueError(
                f"Invalid {description} {repository!r}: expected a reason."
            )
        normalized[key] = reason
    return normalized


def _normalize_owners(owners: Iterable[str], *, description: str) -> frozenset[str]:
    normalized = frozenset(owner.lower() for owner in owners)
    if not normalized:
        raise ValueError(
            f"Invalid {description}: expected at least one owner. Omit the entry to "
            "allow all owners."
        )
    for owner in sorted(normalized):
        if not owner or "/" in owner or owner != owner.strip():
            raise ValueError(f"Invalid {description} {owner!r}: expected an owner.")
    return normalized


@dataclass(frozen=True, slots=True)
class PullRequestTemplate:
    title: str
    body: str
    branch_prefix: str


CopierMigrationValue = bool | int | str
"""A scalar value of a Copier answer in `.copier-answers.yml`.

Any other value type fails the scan of the affected repository.
"""


@dataclass(frozen=True, slots=True)
class CopierMigration:
    """Changes one answer in a repository's `.copier-answers.yml`.

    The migration re-runs `copier update` with the desired value and opens a pull
    request.
    """

    answer_key: str
    """The key in `.copier-answers.yml` whose value the migration changes.

    Repositories whose answers do not contain this key are skipped.
    """

    templates: frozenset[str]
    """The lowercase `host/owner/name` Copier templates this migration applies to."""

    resolve_desired_value: Callable[[CopierMigrationValue], CopierMigrationValue]
    """Maps an answer's current value to its desired value; returning the current value
    skips the repository as up to date.

    Raise a `ValueError` for current values the migration cannot handle.
    """

    pull_request_template: PullRequestTemplate
    """Title, body, and source-branch prefix of the migration pull request."""

    post_migration: Callable[[RepositoryCheckout, RunContext], None] | None = None
    """Optional cleanup hook that runs after `copier update` succeeded, before changes
    are committed."""

    owners: frozenset[str] | None = None
    """The repository owners (users or organizations) this migration may run for.

    `None` allows all owners. Repositories of other owners are skipped. Restrictions in
    `SiteConfig.updater_owners` for `copier-migration` apply as well.
    """

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "templates",
            _normalize_template_repositories(
                self.templates,
                description="Copier migration template",
            ),
        )
        if self.owners is not None:
            object.__setattr__(
                self,
                "owners",
                _normalize_owners(self.owners, description="Copier migration owners"),
            )


DEFAULT_COPIER_MIGRATIONS: dict[str, CopierMigration] = {
    "example": CopierMigration(
        answer_key="example_feature",
        templates=frozenset({"github.com/example/copier-template"}),
        resolve_desired_value=lambda _current_value: True,
        pull_request_template=PullRequestTemplate(
            title="chore: Enable the example feature",
            body="This migration enables an example Copier template feature.",
            branch_prefix="copier-migration",
        ),
    )
}


@dataclass(frozen=True, slots=True)
class PullRequestTemplates:
    github_app_token: PullRequestTemplate
    node_dependency_cooldown: PullRequestTemplate
    zizmor: PullRequestTemplate


_GITHUB_APP_TOKEN_TEMPLATE = PullRequestTemplate(
    title="chore: Migrate create-github-app-token to client-id",
    body="""The `app-id` input of [`actions/create-github-app-token`](https://github.com/actions/create-github-app-token) is [deprecated in favor of `client-id`](https://github.com/actions/create-github-app-token/pull/353).
This PR renames the input in workflow and composite action files that use a compatible action revision. Existing App ID values continue to work with `client-id`, so no secrets or variables need to change. Older or unverified revisions are left unchanged because they may not support the new input.""",
    branch_prefix="github-app-token-client-id",
)

_NODE_DEPENDENCY_COOLDOWN_TEMPLATE = PullRequestTemplate(
    title="chore: Enforce Node supply chain protections",
    body="""This PR configures minimum dependency release ages for bun, pnpm and npm, and blocks exotic subdependencies in pnpm.

These settings delay installing newly published package versions that may have been compromised in a supply chain attack.
Exotic subdependencies can hide malicious code, so pnpm blocks them entirely.""",
    branch_prefix="node-dependency-cooldown-fixes",
)

_ZIZMOR_TEMPLATE = PullRequestTemplate(
    title="chore: Fix GitHub Actions findings with zizmor",
    body="""This PR automatically fixes findings in GitHub Actions workflows using [`zizmor`](https://github.com/woodruffw/zizmor).

The following rules are enabled:
- **ref-version-mismatch**: A ref-version-mismatch occurs when an action is hash-pinned but the associated tag comment (e.g. `# v3.8.1`) does not match the pinned commit. This can cause tools like Dependabot to silently ignore the comment instead of refreshing it.
- **dependabot-cooldown**: Ensures that dependabot configurations include a cooldown period.""",
    branch_prefix="zizmor-fixes",
)


DEFAULT_PULL_REQUEST_TEMPLATES = PullRequestTemplates(
    github_app_token=_GITHUB_APP_TOKEN_TEMPLATE,
    node_dependency_cooldown=_NODE_DEPENDENCY_COOLDOWN_TEMPLATE,
    zizmor=_ZIZMOR_TEMPLATE,
)


@dataclass(frozen=True, slots=True)
class CommitAuthor:
    name: str
    email: str


class SiteConfig(BaseModel):
    """Site-wide configuration provided by a `quant_ranger.site_config` plugin.

    A plugin package exposes a `SiteConfig` instance through the
    `quant_ranger.site_config` entry point group, for example to point
    quant-ranger at a GitHub Enterprise instance:

    ```toml
    [project.entry-points."quant_ranger.site_config"]
    corp = "my_plugin:site_config"
    ```

    At most one site config plugin may be installed. Every field has a
    builtin default, so `SiteConfig()` describes the stock github.com setup
    and is used when no plugin is installed.
    """

    model_config = ConfigDict(frozen=True)

    default_owner: str | None = None
    """Default owner for repository names that omit an owner; the `--owner` CLI option
    wins.

    Set to `None` to require either `--owner` or
    `--all-installed-repositories`.
    """

    default_github_api_url: str = "https://api.github.com"
    """Default GitHub API base URL; the `--github-api-url` CLI option wins."""

    pixi_version_setup_pixi_marker: str = "prefix-dev/setup-pixi"
    """Default marker for workflow files the pixi-version updater may touch; the
    `--setup-pixi-marker` CLI option wins."""

    pull_request_templates: PullRequestTemplates = DEFAULT_PULL_REQUEST_TEMPLATES
    """Titles, bodies, and source-branch prefixes for configurable pull requests."""

    copier_migrations: Mapping[str, CopierMigration] = DEFAULT_COPIER_MIGRATIONS
    """Named Copier migrations available through `--migration`.

    Setting this replaces the builtin example entirely.
    """

    fallback_commit_author: CommitAuthor | None = None
    """Optional commit author used for GitHub App authentication via private-key
    credentials or an installation token. Personal tokens keep committing as the
    authenticated user.

    Configure this when using GitHub App credentials so commits are attributed and
    verified correctly. GitHub noreply email schema:

    `<account-id>+<login>@users.noreply.github.com`

    Other GitHub instances may use a different schema.
    """

    copier_trusted_templates: frozenset[str] = frozenset()
    """The lowercase `host/owner/name` copier templates that may run with `--trust`.
    Setting this replaces the builtin allowlist entirely.

    For example:
    `frozenset({"github.com/quantco/copier-template-python-open-source"})`.

    Trusted templates execute arbitrary code with the runner's GitHub token.
    Before listing a template, we strongly recommend that its repository has a branch ruleset
    protecting `main` and a tag ruleset protecting all tags. Both ruleset names
    should clearly mark the repository as trusted by quant-ranger, for example:
    "don't remove, template is trusted by quant-ranger".
    """

    copier_shared_templates: frozenset[str] | None = None
    """The lowercase `host/owner/name` Copier templates that Copier may read with
    credentials, or `None` to give Copier the credentials of the updated repository.

    By default, Copier clones templates with the token of the updated repository, which
    can read all repositories of its installation. Setting this limits Copier to the
    listed templates: quant-ranger mints tokens of each owner's GitHub App installation
    that can only read the owner's listed templates, and git sends them only for the
    template's URLs. Other templates are cloned without credentials, so only public
    ones work. This also lets repositories of other organizations read the listed
    private templates. A run fails if the app has no installation for a template's
    owner. A personal access token cannot be limited to repositories, so Copier gets it
    for the listed templates' URLs.

    For example:
    `frozenset({"github.com/quantco/copier-template-python"})`.
    """

    updater_owners: Mapping[str, frozenset[str]] = {}
    """Repository owners (users or organizations) each updater may run for, keyed by
    updater name.

    Updaters without an entry run for all owners. Repositories of other owners are
    skipped, including repositories passed explicitly with `--repository`. Every key
    must name an available updater; the CLI refuses to start otherwise.

    For example: `{"pixi-version": frozenset({"quantco"})}`.
    """

    updater_ignored_repositories: Mapping[str, Mapping[str, str]] = {}
    """Repositories each updater skips, keyed by updater name and then by `owner/name`,
    each with the reason it is skipped.

    Updaters without an entry process every repository. Listed repositories are skipped
    before scanning, including repositories passed explicitly with `--repository`, and
    the reason is logged. Repositories are matched case-insensitively. Every key must
    name an available updater; the CLI refuses to start otherwise.

    For example:
    `{"zizmor": {"octo-org/legacy-app": "Workflows are generated by another tool."}}`.
    """

    @field_validator("updater_owners", mode="after")
    @classmethod
    def _normalize_updater_owners(
        cls,
        value: Mapping[str, frozenset[str]],
    ) -> Mapping[str, frozenset[str]]:
        return {
            updater: _normalize_owners(
                owners,
                description=f"owners for updater {updater!r}",
            )
            for updater, owners in value.items()
        }

    @field_validator("updater_ignored_repositories", mode="after")
    @classmethod
    def _normalize_updater_ignored_repositories(
        cls,
        value: Mapping[str, Mapping[str, str]],
    ) -> Mapping[str, Mapping[str, str]]:
        return {
            updater: _normalize_ignored_repositories(
                repositories,
                description=f"ignored repository for updater {updater!r}",
            )
            for updater, repositories in value.items()
        }

    @field_validator("copier_shared_templates", mode="after")
    @classmethod
    def _normalize_shared_templates(
        cls,
        value: frozenset[str] | None,
    ) -> frozenset[str] | None:
        if value is None:
            return None
        return _normalize_template_repositories(
            value,
            description="shared template",
        )

    @field_validator("copier_trusted_templates", mode="after")
    @classmethod
    def _normalize_trusted_templates(
        cls,
        value: frozenset[str],
    ) -> frozenset[str]:
        return _normalize_template_repositories(
            value,
            description="trusted template",
        )

    @model_validator(mode="after")
    def _check_copier_migration_owners(self) -> Self:
        updater_owners = self.updater_owners.get(_COPIER_MIGRATION_UPDATER)
        if updater_owners is None:
            return self
        for name, migration in self.copier_migrations.items():
            if migration.owners is not None and not migration.owners & updater_owners:
                raise ValueError(
                    f"Copier migration {name!r} shares no owner with "
                    f"`updater_owners[{_COPIER_MIGRATION_UPDATER!r}]`, so it could "
                    "never run."
                )
        return self
