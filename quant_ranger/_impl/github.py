import base64
import os
import re
import threading
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast, override

import jwt
from github import Auth, Github, GithubException, GithubIntegration
from github.Commit import Commit
from github.GithubException import UnknownObjectException
from github.Installation import Installation
from github.InstallationAuthorization import InstallationAuthorization
from github.IssueComment import IssueComment
from github.PaginatedList import PaginatedList
from github.PullRequest import PullRequest
from github.Repository import Repository as GitHubRepository
from rich.console import Group
from rich.rule import Rule
from rich.syntax import Syntax
from rich.text import Text

from quant_ranger._impl.git import (
    QUANT_RANGER_TRAILER,
    RepositoryCheckout,
    git_config_args,
)
from quant_ranger._impl.helpers import (
    CommandError,
    ExecOutput,
    get_exec_output_silently,
    pluralize,
    truncate_lines,
)
from quant_ranger._impl.logger import Logger, PrefixLogger, progress
from quant_ranger._impl.models import RepositoryRef
from quant_ranger._impl.site_config import CommitAuthor

# GitHub rejects pull request bodies and comments longer than this.
MAX_PULL_REQUEST_BODY_LENGTH = 65_536
# Leaves room for the hidden marker that identifies a comment as quant-ranger's.
MAX_PULL_REQUEST_COMMENT_LENGTH = MAX_PULL_REQUEST_BODY_LENGTH - 256


@dataclass(frozen=True, slots=True)
class PullRequestOptions:
    """Content and target of a pull request opened or updated by quant-ranger.

    `comments` are conversation comments that follow the body, in order. On every
    update, quant-ranger edits its existing comments in place, posts missing ones,
    and deletes those that are no longer needed, so the pull request always shows
    exactly these comments. The body can be at most `MAX_PULL_REQUEST_BODY_LENGTH`
    and each comment at most `MAX_PULL_REQUEST_COMMENT_LENGTH` characters long.
    """

    title: str
    body: str
    source_branch: str
    quant_ranger_id: str
    target_branch: str | None = None
    labels: list[str] = field(default_factory=list)
    comments: Sequence[str] = ()

    def __post_init__(self) -> None:
        if len(self.body) > MAX_PULL_REQUEST_BODY_LENGTH:
            raise ValueError(
                f"Pull request body has {len(self.body)} characters, more than the "
                f"maximum of {MAX_PULL_REQUEST_BODY_LENGTH}."
            )
        for index, comment in enumerate(self.comments):
            if len(comment) > MAX_PULL_REQUEST_COMMENT_LENGTH:
                raise ValueError(
                    f"Pull request comment {index} has {len(comment)} characters, "
                    f"more than the maximum of {MAX_PULL_REQUEST_COMMENT_LENGTH}."
                )


# See: https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/about-authentication-to-github#githubs-token-formats
_GITHUB_APP_INSTALLATION_TOKEN_PREFIX = "ghs_"


class GitHubError(RuntimeError):
    """Wrapper for errors raised by GitHub operations."""


def git_basic_auth(token: str) -> str:
    credential = f"x-access-token:{token}".encode()
    return base64.b64encode(credential).decode()


def _filename_matches(filename: str | re.Pattern[str], basename: str) -> bool:
    if isinstance(filename, str):
        return basename == filename
    return filename.fullmatch(basename) is not None


@dataclass(frozen=True, slots=True)
class GitHubAppCredentials:
    client_id: str
    private_key: str


def resolve_github_app_credentials() -> GitHubAppCredentials | None:
    """Resolve GitHub App credentials from the environment.

    Reads `GH_APP_CLIENT_ID` and `GH_APP_PRIVATE_KEY` (PEM contents). Returns
    None when neither is set; raises when only one of the two is set.
    """
    client_id = os.environ.get("GH_APP_CLIENT_ID") or None
    private_key = os.environ.get("GH_APP_PRIVATE_KEY") or None

    if client_id is None and private_key is None:
        return None
    if client_id is None or private_key is None:
        raise GitHubError(
            "GitHub App authentication needs both GH_APP_CLIENT_ID and "
            "GH_APP_PRIVATE_KEY (PEM contents) to be set."
        )
    return GitHubAppCredentials(client_id=client_id, private_key=private_key)


# Variables `gh` reads to locate its config and state directories. Without
# `HOME`, gh falls back to a relative `.local/state/gh` in the working directory
# and writes its `device-id` there.
_GH_ENV_VARS = ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "GH_CONFIG_DIR")


def _gh_env() -> dict[str, str]:
    """Return the environment variables `gh` needs to find its config and state."""
    return {
        name: value
        for name in _GH_ENV_VARS
        if (value := os.environ.get(name)) is not None
    }


def resolve_github_token(*, use_gh: bool = False) -> str | None:
    """Resolve a GitHub token for local CLI runs."""
    if use_gh:
        # Doesn't pass logger to avoid logging any secrets at debug level.

        output = get_exec_output_silently(
            ["gh", "auth", "token"], env=_gh_env(), ignore_return_code=True
        )
        if output.exit_code == 0:
            return output.stdout.strip() or None

        # Strip stdout to not expose potential token
        raise CommandError(
            "Failed to get GitHub token from `gh auth token`.",
            output=ExecOutput(
                exit_code=output.exit_code,
                stdout="(redacted)",
                stderr=output.stderr,
            ),
        )

    for env_var in ("GH_TOKEN", "GITHUB_TOKEN"):
        env_token = os.environ.get(env_var)
        if env_token:
            return env_token

    return None


def app_installation_clients(
    credentials: GitHubAppCredentials,
    *,
    logger: Logger,
    api_url: str,
    fallback_commit_author: CommitAuthor | None,
    publish_changes: bool = False,
    force_push: bool = False,
    show_pr_details: bool = False,
    pr_details_diff_lines: int | None = None,
) -> list[GitHubClient]:
    """Return one client per installation of the GitHub App.

    Each client authenticates as its installation and refreshes the installation token
    automatically, so runs are not bound by the one-hour token lifetime.
    """
    app_auth = Auth.AppAuth(credentials.client_id, credentials.private_key)
    integration = GithubIntegration(auth=app_auth, base_url=api_url)
    try:
        installations = list(integration.get_installations())
    # JWT signing raises jwt.InvalidKeyError (or ValueError) for malformed
    # private keys before any request is made.
    except (GithubException, jwt.PyJWTError, ValueError) as error:
        raise GitHubError(
            "Failed to list installations for the GitHub App. Check the client "
            "ID and private key."
        ) from error

    clients = [
        GitHubClient(
            installation,
            # Prefix all logging with the org/user so the per-installation
            # runs are distinguishable.
            logger=PrefixLogger(f"[{installation.account.login}] ", logger),
            api_url=api_url,
            fallback_commit_author=fallback_commit_author,
            publish_changes=publish_changes,
            force_push=force_push,
            show_pr_details=show_pr_details,
            pr_details_diff_lines=pr_details_diff_lines,
        )
        for installation in installations
    ]
    logger.info(
        f"Authenticated as a GitHub App with {pluralize(len(clients), 'installation')}."
    )
    return clients


class GitHubClient:
    """Small PyGithub-backed client used by updater helpers."""

    def __init__(
        self,
        token_or_installation: str | Installation,
        logger: Logger,
        api_url: str,
        fallback_commit_author: CommitAuthor | None,
        publish_changes: bool = False,
        force_push: bool = False,
        show_pr_details: bool = False,
        pr_details_diff_lines: int | None = None,
        repository_scope: Collection[str] | None = None,
    ) -> None:
        self._token_or_installation = token_or_installation
        self.logger = logger
        self.api_url = api_url
        self.fallback_commit_author = fallback_commit_author
        self.publish_changes = publish_changes
        self.force_push = force_push
        self.show_pr_details = show_pr_details
        self.pr_details_diff_lines = pr_details_diff_lines
        self._thread_local = threading.local()
        auth: Auth.Auth
        if isinstance(token_or_installation, str):
            if repository_scope is not None:
                raise GitHubError(
                    "A repository scope requires GitHub App installation credentials."
                )
            auth = Auth.Token(token_or_installation)
        else:
            # An Installation obtained via app-JWT auth carries an
            # AppInstallationAuth that mints and auto-refreshes tokens.
            auth = cast(Auth.Auth, token_or_installation.requester.auth)
            if repository_scope is not None:
                auth = _RepositoryScopedInstallationAuth(
                    cast(Auth.AppInstallationAuth, auth),
                    repository_scope,
                )
        self._auth = auth
        self._github_factory: Callable[[], Github] = lambda: Github(
            auth=auth,
            base_url=api_url,
            per_page=100,
        )

        self._repo_tags: dict[str, tuple[str, ...]] = {}
        self._repo_tags_lock = threading.RLock()

        self._commit_author_data: CommitAuthor | None = None
        self._commit_author_lock = threading.RLock()

    @property
    def token(self) -> str:
        """Return a currently valid token.

        For an installation, reading the token from its auth refreshes it when it is
        about to expire.
        """
        if isinstance(self._token_or_installation, str):
            return self._token_or_installation
        return cast(Auth.AppInstallationAuth, self._auth).token

    def with_repository_scope(self, repository_names: Collection[str]) -> GitHubClient:
        """Return a client that can only read the given repositories.

        The repositories belong to the installation's owner. Its tokens are minted with
        `contents: read` for exactly these repositories, so they can be handed to tools
        that should not see the rest of the installation.
        """
        return GitHubClient(
            self._token_or_installation,
            logger=self.logger,
            api_url=self.api_url,
            fallback_commit_author=self.fallback_commit_author,
            repository_scope=repository_names,
        )

    @property
    def installation_owner(self) -> str | None:
        """Return the login of the account the installation belongs to."""
        if isinstance(self._token_or_installation, str):
            return None
        return self._token_or_installation.account.login

    @property
    def _is_installation_auth(self) -> bool:
        return isinstance(
            self._token_or_installation, Installation
        ) or _is_github_app_installation_token(self.token)

    @property
    def github(self) -> Github:
        github = getattr(self._thread_local, "github", None)
        if github is None:
            github = self._github_factory()
            self._thread_local.github = github
        return github

    @property
    def _repositories(self) -> dict[str, GitHubRepository]:
        repositories: dict[str, GitHubRepository] | None = getattr(
            self._thread_local,
            "repositories",
            None,
        )
        if repositories is None:
            repositories = {}
            self._thread_local.repositories = repositories
        return repositories

    def installed_repositories(self) -> list[RepositoryRef]:
        """Return repositories available to the app installation.

        Requesting all installed repositories is only possible with GitHub App
        credentials.
        """
        if not isinstance(installation := self._token_or_installation, Installation):
            raise GitHubError(
                "`--all-installed-repositories` can only be used with GitHub App "
                "credentials."
            )

        self.logger.info("Discovering installed GitHub App repositories...")
        try:
            return self._filter_active_repositories(installation.get_repos())
        except GithubException as error:
            raise GitHubError(
                "Failed to fetch repositories accessible to the GitHub App installation."
            ) from error

    def active_repositories(self, owner: str) -> list[RepositoryRef]:
        self.logger.info(f"Discovering repositories in {owner}...")

        try:
            repos = self.github.get_organization(owner).get_repos(type="all")
            return self._filter_active_repositories(repos)
        except UnknownObjectException as error:
            raise GitHubError(
                f"GitHub owner {owner!r} was not found or is inaccessible."
            ) from error
        except GithubException as error:
            raise GitHubError(
                f"Failed to fetch repositories from GitHub for {owner}."
            ) from error

    def _filter_active_repositories(
        self,
        repos: PaginatedList[GitHubRepository],
    ) -> list[RepositoryRef]:
        active: list[RepositoryRef] = []
        archived_count = 0
        empty_count = 0
        repositories = self._repositories

        for repo in progress(
            repos,
            logger=self.logger,
            description="Fetching repositories",
            total=repos.totalCount,
        ):
            if repo.archived:
                archived_count += 1
                continue
            if repo.size == 0:
                # Size is in kilobytes, so do a slower branch lookup for truly empty repos.
                # repo.size == 0 may still contain repos with a size below 1 KB but not zero!
                try:
                    # For truly empty repositories default_branch will be `main` for GitHub.
                    # But it doesn't actually exist and raise an exception that we test.
                    repo.get_branch(repo.default_branch)
                except UnknownObjectException:
                    empty_count += 1
                    continue

            repository = RepositoryRef(
                owner=repo.owner.login,
                name=repo.name,
                branch=repo.default_branch,
            )
            repositories[repository.full_name] = repo
            active.append(repository)
        self.logger.info(
            f"Discovered {pluralize(len(active), 'active repository', 'active repositories')} "
            f"and skipped {pluralize(archived_count, 'archived repository', 'archived repositories')} "
            f"and {pluralize(empty_count, 'empty repository', 'empty repositories')}."
        )
        return active

    def get_github_repository(self, repository_ref: RepositoryRef) -> GitHubRepository:
        repositories = self._repositories
        if repository_ref.full_name in repositories:
            return repositories[repository_ref.full_name]

        try:
            github_repo = self.github.get_repo(repository_ref.full_name)
        except UnknownObjectException as error:
            raise GitHubError(
                f"Repository {repository_ref.full_name} was not found or is inaccessible."
            ) from error

        repositories[repository_ref.full_name] = github_repo
        return github_repo

    def get_repository_url(self, repository_ref: RepositoryRef) -> str:
        return self.get_github_repository(repository_ref).html_url

    def get_latest_release(self, owner: str, name: str) -> str:
        repository_ref = RepositoryRef(owner=owner, name=name)
        release = self.get_github_repository(repository_ref).get_latest_release()

        tag_name = release.tag_name
        if not tag_name:
            raise GitHubError(
                f"Latest release for {repository_ref.full_name} has no tag name."
            )
        return tag_name

    def get_repo_tags(self, owner: str, name: str) -> list[str]:
        repository_ref = RepositoryRef(owner=owner, name=name)
        with self._repo_tags_lock:
            if repository_ref.full_name not in self._repo_tags:
                self._repo_tags[repository_ref.full_name] = tuple(
                    tag.name
                    for tag in self.get_github_repository(repository_ref).get_tags()
                )
            return list(self._repo_tags[repository_ref.full_name])

    def get_repo_tag_message(self, owner: str, name: str, tag: str) -> str | None:
        repository_ref = RepositoryRef(owner=owner, name=name)
        github_repo = self.get_github_repository(repository_ref)
        tag_ref = github_repo.get_git_ref(f"tags/{tag}")

        if tag_ref.object.type == "tag":
            return github_repo.get_git_tag(tag_ref.object.sha).message

        try:
            release = github_repo.get_release(tag)
        except UnknownObjectException:
            return None
        return release.body or None

    def find_files_by_name(
        self,
        repository_ref: RepositoryRef,
        filename: str | re.Pattern[str],
    ) -> list[str]:
        github_repo = self.get_github_repository(repository_ref)
        branch = repository_ref.branch or github_repo.default_branch
        filename_description = (
            filename if isinstance(filename, str) else filename.pattern
        )

        try:
            tree = github_repo.get_git_tree(branch, recursive=True)
        except GithubException as error:
            # Skip branches with no files (404), those throw an error for this function
            if error.status in {404}:
                self.logger.debug(
                    f"Failed to find {filename_description} in "
                    f"{repository_ref.display_name}: "
                    f"{error.data.get('message', 'Unknown error')} "
                    f"(HTTP {error.status})"
                )
                return []

            self.logger.error(
                f"Error while searching for {filename_description} in "
                f"{repository_ref.display_name}."
            )
            raise error

        return [
            item.path
            for item in tree.tree
            if item.path is not None
            and item.type == "blob"
            and _filename_matches(filename, Path(item.path).name)
        ]

    def get_file_content(self, repository_ref: RepositoryRef, path: str) -> str | None:
        github_repo = self.get_github_repository(repository_ref)
        branch = repository_ref.branch or github_repo.default_branch
        try:
            content = github_repo.get_contents(path, ref=branch)
        except UnknownObjectException:
            return None

        if isinstance(content, list):
            return None

        return content.decoded_content.decode()

    def list_open_pull_requests(
        self,
        repository_ref: RepositoryRef,
        source_branch: str,
        target_branch: str,
    ) -> list[PullRequest]:
        github_repo = self.get_github_repository(repository_ref)
        # GitHub's head filter misses same-org fork PRs, so list by base branch
        # and filter locally to avoid trying to create a duplicate PR.
        if github_repo.fork:
            pull_requests = github_repo.get_pulls(
                state="open",
                base=target_branch,
            )
            return [
                pull_request
                for pull_request in pull_requests
                if pull_request.head.ref == source_branch
                and pull_request.head.user.login.lower() == repository_ref.owner.lower()
            ]

        pull_requests = github_repo.get_pulls(
            state="open",
            head=f"{repository_ref.owner}:{source_branch}",
        )
        return [
            pull_request
            for pull_request in pull_requests
            if pull_request.base.ref == target_branch
        ]

    def clone_repository(
        self,
        repository_ref: RepositoryRef,
        *,
        directory: str | Path | None = None,
    ) -> RepositoryCheckout:
        checkout_path = Path(directory or repository_ref.name)
        github_repo = self.get_github_repository(repository_ref)
        branch = repository_ref.branch or github_repo.default_branch
        extra_args = ["-b", branch] if repository_ref.branch else []
        get_exec_output_silently(
            [
                "git",
                *git_config_args(self._git_auth_config()),
                "clone",
                "--depth",
                "1",
                github_repo.clone_url,
                *extra_args,
                str(checkout_path),
            ],
            logger=self.logger,
            redact=self._git_auth_secrets(),
            env={"GIT_LFS_SKIP_SMUDGE": "1"},
        )
        return RepositoryCheckout(
            checkout_path,
            repository_ref,
        )

    def create_pull_request(
        self,
        repository_checkout: RepositoryCheckout,
        options: PullRequestOptions,
        logger: Logger,
    ) -> bool:
        target_branch = (
            options.target_branch
            or self.get_github_repository(
                repository_checkout.repository_ref
            ).default_branch
        )
        author = self._commit_author()
        repository_checkout.checkout_branch(options.source_branch, logger)
        repository_checkout.commit_with_author(
            options.title,
            author_name=author.name,
            author_email=author.email,
            user_name=author.name,
            user_email=author.email,
            quant_ranger_id=options.quant_ranger_id,
            logger=logger,
        )

        logger.debug("Creating or updating a pull request...")
        open_pull_requests = self.list_open_pull_requests(
            repository_checkout.repository_ref,
            options.source_branch,
            target_branch,
        )

        pull_request: PullRequest | None = None
        if open_pull_requests:
            logger.debug("Found existing pull request.")
            pull_request = open_pull_requests[0]
            commits = list(pull_request.get_commits())
            if any(not _is_safe_to_overwrite(commit) for commit in commits):
                if not self.force_push:
                    logger.info("Pull request has manual changes. Refusing to update.")
                    return False
                logger.warning(
                    "Pull request has manual changes. Overwriting them because "
                    "--force-push is set."
                )

        if self.show_pr_details:
            logger.info_panel(
                "Pull request details",
                _pull_request_details(
                    options,
                    changed_file_count=len(
                        repository_checkout.head_commit_files(logger)
                    ),
                    target_branch=target_branch,
                    diff=repository_checkout.head_commit_diff(),
                    diff_lines=self.pr_details_diff_lines,
                ),
            )

        if not self.publish_changes:
            return True

        repository_checkout.force_push_branch(
            options.source_branch,
            logger,
            config=self._git_auth_config(),
            redact=self._git_auth_secrets(),
        )

        if pull_request is not None:
            pull_request.edit(title=options.title, body=options.body)
            logger.debug("Successfully updated pull request.")
            self._sync_comments(pull_request, options, logger)
        else:
            pull_request = self.get_github_repository(
                repository_checkout.repository_ref
            ).create_pull(
                title=options.title,
                body=options.body,
                head=options.source_branch,
                base=target_branch,
            )
            logger.debug("Successfully created a pull request.")
            # A new pull request has no comments to update or delete.
            for index, comment in enumerate(options.comments):
                pull_request.create_issue_comment(
                    _comment_body(options.quant_ranger_id, index, comment)
                )

        if options.labels:
            pull_request.add_to_labels(*options.labels)
        return True

    def _sync_comments(
        self,
        pull_request: PullRequest,
        options: PullRequestOptions,
        logger: Logger,
    ) -> None:
        """Make quant-ranger's comments on the pull request match `options.comments`.

        Comments are matched by position. Only the leading comments that are still
        in order are kept and edited; all other comments of this updater are deleted
        and the missing ones are posted after the kept ones, so the comments always
        appear in the order of `options.comments`.
        """
        kept: list[IssueComment] = []
        stale: list[IssueComment] = []
        for comment in pull_request.get_issue_comments():
            index = _comment_index(comment.body, options.quant_ranger_id)
            if index is None or not self._is_own_comment(comment):
                continue
            if index == len(kept) and index < len(options.comments):
                kept.append(comment)
            else:
                stale.append(comment)

        for comment in stale:
            comment.delete()
        for index, comment in enumerate(options.comments):
            body = _comment_body(options.quant_ranger_id, index, comment)
            if index >= len(kept):
                pull_request.create_issue_comment(body)
            elif kept[index].body != body:
                # Editing does not notify subscribers, posting does.
                kept[index].edit(body)
        logger.debug(
            f"Synced {pluralize(len(options.comments), 'pull request comment')}, "
            f"deleted {len(stale)}."
        )

    def _is_own_comment(self, comment: IssueComment) -> bool:
        """Whether quant-ranger may edit or delete the comment.

        With GitHub App authentication, comments are posted by the app's bot account;
        otherwise by the user the token belongs to.
        """
        user = comment.user
        if user is None:
            return False
        if self._is_installation_auth:
            return user.type == "Bot"
        return user.login == self._commit_author().name

    def _commit_author(self) -> CommitAuthor:
        with self._commit_author_lock:
            if self._commit_author_data is None:
                if self._is_installation_auth:
                    if self.fallback_commit_author is None:
                        raise GitHubError(
                            "A fallback commit author is required when using GitHub "
                            "App authentication. Configure `fallback_commit_author` in "
                            "the site config."
                        )
                    self.logger.debug(
                        "Falling back to the "
                        f"{self.fallback_commit_author.name} commit author."
                    )
                    self._commit_author_data = self.fallback_commit_author
                    return self._commit_author_data

                user = self.github.get_user()
                self._commit_author_data = CommitAuthor(
                    name=user.login,
                    email=f"{user.id}+{user.login}@users.noreply.github.com",
                )
            return self._commit_author_data

    def _git_auth_config(self) -> list[str]:
        return [f"http.extraHeader=AUTHORIZATION: basic {git_basic_auth(self.token)}"]

    def _git_auth_secrets(self) -> list[str]:
        return [self.token, git_basic_auth(self.token)]

    def check_ref_exists(self, repository_ref: RepositoryRef) -> bool:
        try:
            github_repo = self.get_github_repository(repository_ref)
            branch = repository_ref.branch or github_repo.default_branch
            github_repo.get_branch(branch)
            return True
        except UnknownObjectException, GitHubError:
            return False


def _comment_marker(quant_ranger_id: str, index: int) -> str:
    return f"<!-- quant-ranger:{quant_ranger_id}:comment:{index} -->"


_COMMENT_MARKER = re.compile(
    r"<!-- quant-ranger:(?P<id>[^:]+):comment:(?P<index>\d+) -->"
)


def _comment_body(quant_ranger_id: str, index: int, comment: str) -> str:
    return f"{_comment_marker(quant_ranger_id, index)}\n{comment}"


def _comment_index(body: str, quant_ranger_id: str) -> int | None:
    """Return the position of a comment posted for `quant_ranger_id`, if any."""
    match = _COMMENT_MARKER.match(body)
    if match is None or match["id"] != quant_ranger_id:
        return None
    return int(match["index"])


class _RepositoryScopedInstallationAuth(Auth.AppInstallationAuth):
    """Installation auth whose tokens can only read the given repositories.

    PyGithub cannot request repository-scoped installation tokens, so this sends the
    `repositories` field of the access-token request itself.
    """

    def __init__(
        self,
        installation_auth: Auth.AppInstallationAuth,
        repository_names: Collection[str],
    ) -> None:
        # The installation auth's requester authenticates as the app itself.
        app_requester = installation_auth.requester
        super().__init__(
            cast(Auth.AppAuth, app_requester.auth),
            installation_auth.installation_id,
            token_permissions={"contents": "read"},
        )
        self._repository_names = sorted(repository_names)
        self.withRequester(app_requester)

    @override
    def _get_installation_authorization(self) -> InstallationAuthorization:
        headers, response = self.requester.requestJsonAndCheck(
            "POST",
            f"/app/installations/{self.installation_id}/access_tokens",
            input={
                "repositories": self._repository_names,
                "permissions": self.token_permissions,
            },
        )
        return InstallationAuthorization(
            requester=self.requester,
            headers=headers,
            attributes=response,
        )


def _is_safe_to_overwrite(commit: Commit) -> bool:
    return _commit_author_type(commit) == "Bot" or _commit_has_quant_ranger_trailer(
        commit
    )


def _is_github_app_installation_token(token: str) -> bool:
    return token.startswith(_GITHUB_APP_INSTALLATION_TOKEN_PREFIX)


def _commit_has_quant_ranger_trailer(commit: Commit) -> bool:
    return any(
        line.startswith(f"{QUANT_RANGER_TRAILER}:")
        for line in _commit_message(commit).splitlines()
    )


def _commit_author_type(commit: Commit) -> str | None:
    return getattr(commit.author, "type", None)


def _commit_message(commit: Commit) -> str:
    commit_data = getattr(commit, "commit", None)
    return getattr(commit_data, "message", "")


def _pull_request_details(
    options: PullRequestOptions,
    *,
    changed_file_count: int,
    target_branch: str,
    diff: str,
    diff_lines: int | None,
) -> Group:
    labels = ", ".join(options.labels) or "none"
    comments = (
        f", {pluralize(len(options.comments), 'comment')}" if options.comments else ""
    )
    metadata = (
        f"{options.source_branch} -> {target_branch}, "
        f"{pluralize(changed_file_count, 'changed file')}, "
        f"body {len(options.body)} chars{comments}, labels: {labels}"
    )
    if diff_lines is not None:
        diff = truncate_lines(diff, max_lines=diff_lines)
    return Group(
        Text(options.title, style="bold"),
        Text(metadata),
        Rule(style="default"),
        Syntax(
            diff or "(no changes)",
            "diff",
            theme="ansi_dark",
            background_color="default",
        ),
    )
