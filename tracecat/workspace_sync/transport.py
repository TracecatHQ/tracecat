"""Provider-neutral VCS transport interfaces and GitHub implementation."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import itertools
import json
import re
import tarfile
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email.utils import parseaddr
from functools import partial
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Literal, NoReturn, Protocol
from urllib.parse import quote, unquote, urlparse

import httpx
from pydantic import BaseModel, JsonValue
from pydantic import ValidationError as PydanticValidationError

from tracecat.db.models import User
from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError
from tracecat.feature_flags import FeatureFlag, is_feature_enabled
from tracecat.git.plumbing import GitPlumbing, GitRefConflictError, validate_path
from tracecat.git.types import GitUrl
from tracecat.managed_resources.include import PACKAGE_INCLUDE_FILENAME
from tracecat.registry.repositories.schemas import (
    GitBranchInfo,
    GitCommitInfo,
    GitTagInfo,
)
from tracecat.service import BaseWorkspaceService
from tracecat.sync import CommitInfo, PushStatus
from tracecat.vcs.bitbucket.app import (
    BitbucketError,
    BitbucketTokenService,
    BitbucketTransportError,
)
from tracecat.vcs.bitbucket.git import BitbucketGit, repository_path
from tracecat.vcs.bitbucket.types import (
    BitbucketBranch,
    BitbucketCommit,
    BitbucketPage,
    BitbucketPullRequest,
    BitbucketRepository,
    BitbucketTag,
)
from tracecat.vcs.bitbucket_data_center.app import BitbucketDataCenterTokenService
from tracecat.vcs.bitbucket_data_center.types import (
    DataCenterBranch,
    DataCenterCommit,
    DataCenterPage,
    DataCenterPullRequest,
    DataCenterTag,
)
from tracecat.vcs.github.types import GitHubTagRefsResponse
from tracecat.vcs.gitlab.app import GitLabApiError, GitLabError, GitLabTokenService
from tracecat.vcs.gitlab.schemas import GitLabTokenCredentials
from tracecat.vcs.gitlab.types import (
    GitLabBranch,
    GitLabCommit,
    GitLabCommitAction,
    GitLabCompareParams,
    GitLabCompareResult,
    GitLabCreateBranchParams,
    GitLabCreateCommitPayload,
    GitLabCreateMergeRequestPayload,
    GitLabListCommitsParams,
    GitLabListMergeRequestsParams,
    GitLabListTagsParams,
    GitLabMergeRequest,
    GitLabProject,
    GitLabTag,
    GitLabTreeEntry,
    GitLabTreeParams,
)
from tracecat.workspace_sync.enums import VcsProvider
from tracecat.workspace_sync.schemas import (
    MANIFEST_FILENAME,
    WorkspaceManifest,
    manifest_resource_roots,
    workspace_manifest_from_json,
)
from tracecat.workspace_sync.tags import (
    GITHUB_LIST_TAGS_QUERY,
    TAG_PAGE_MAX,
    TagCommit,
    bitbucket_tag_commit,
    decode_tag_cursor,
    encode_tag_cursor,
    github_tag_commit,
    github_upstream_status,
    gitlab_commit_date,
    gitlab_tag_commit,
)
from tracecat.workspace_sync.types import SyncCommitConflictError
from tracecat.workspaces.service import WorkspaceService

if TYPE_CHECKING:
    from github.GitTreeElement import GitTreeElement
    from github.InputGitTreeElement import InputGitTreeElement
    from github.Repository import Repository


@dataclass(frozen=True)
class VcsTreeSnapshot:
    """Snapshot of workspace sync files read from a single commit."""

    commit_sha: str
    """Resolved commit SHA the snapshot was read from."""
    tree_sha: str | None
    """SHA of the commit's root tree, when the provider exposes it."""
    files: dict[str, str]
    """Map of repository path to decoded UTF-8 file content."""
    blob_paths: frozenset[str] = field(default_factory=frozenset)
    """All blob paths present in the tree, including non-UTF-8 blobs."""


class VcsSyncTransport(Protocol):
    """Transport that can read and write workspace sync files."""

    async def read_files(
        self,
        *,
        url: GitUrl,
        ref: str,
        ref_kind: Literal["branch", "commit"] | None = None,
        resource_filter: Callable[[str], bool] | None = None,
    ) -> VcsTreeSnapshot:
        """Read workspace sync files at a ref.

        ``resource_filter`` limits which resource files have their contents
        fetched; ``blob_paths`` still lists every file. The manifest and the
        package include file are always read.
        """
        ...

    async def write_files(
        self,
        *,
        url: GitUrl,
        files: dict[str, str],
        message: str,
        branch: str,
        create_pr: bool,
        pr_base_branch: str | None = None,
        branch_start_ref: str | None = None,
        delete_missing_paths_under: Sequence[str] = (),
        expected_commit_sha: str | None = None,
        operation_id: uuid.UUID | None = None,
    ) -> CommitInfo:
        """Commit workspace sync files to a branch."""
        ...

    async def list_commits(
        self,
        *,
        url: GitUrl,
        branch: str = "main",
        limit: int = 10,
    ) -> list[GitCommitInfo]:
        """List commits from a branch."""
        ...

    async def branch_exists(self, *, url: GitUrl, branch: str) -> bool:
        """Resolve one exact branch; propagate permission and transport errors."""
        ...

    async def list_branches(
        self,
        *,
        url: GitUrl,
        limit: int = 100,
    ) -> list[GitBranchInfo]:
        """List repository branches."""
        ...

    async def list_tags(
        self,
        *,
        url: GitUrl,
        limit: int = 100,
        cursor: str | None = None,
    ) -> tuple[list[GitTagInfo], str | None]:
        """Return one page of tags, newest first, and the next page's cursor.

        Tags are ordered newest first by the provider's tag or commit date.
        The page size is ``min(limit, 100)``. ``cursor`` is an opaque token
        from a previous call on the same repository; ``None`` starts at the
        newest tag, and ``None`` is returned after the last page. Reusing a
        cursor with a different effective page size, or passing a malformed
        one, may raise ``TracecatValidationError``. Malformed tags, tags that do not point at
        a commit, and undated tags are skipped with a warning, so a page can
        hold fewer tags than its page size.
        """
        ...

    async def create_tag(self, *, url: GitUrl, tag: str, sha: str) -> None:
        """Create a lightweight tag ``tag`` pointing at commit ``sha``.

        Raises a ``VcsProviderError`` if the provider refuses, for example
        because the tag already exists.
        """
        ...


class VcsTransportFactory(Protocol):
    """Factory for provider-specific workspace sync transports."""

    def __call__(
        self,
        provider: VcsProvider,
        *,
        session: Any,
        role: Any,
    ) -> VcsSyncTransport:
        """Return a transport for the requested provider."""
        ...


def vcs_transport_for_provider(
    provider: VcsProvider,
    *,
    session: Any,
    role: Any,
) -> VcsSyncTransport:
    """Return the workspace sync transport for the configured provider."""
    match provider:
        case VcsProvider.GITHUB:
            return GitHubWorkspaceSyncTransport(session=session, role=role)
        case VcsProvider.GITLAB:
            return GitLabWorkspaceSyncTransport(session=session, role=role)
        case VcsProvider.BITBUCKET_DATA_CENTER:
            return BitbucketDataCenterWorkspaceSyncTransport(session=session, role=role)
        case VcsProvider.BITBUCKET:
            return BitbucketWorkspaceSyncTransport(session=session, role=role)


def sync_commit_message(message: str, operation_id: uuid.UUID | None) -> str:
    """Identify durable writes without changing their user-facing PR title."""
    if operation_id is None:
        return message
    return f"{message}\n\nTracecat-Sync-Operation: {operation_id}"


def _normalized_roots(roots: Sequence[str]) -> tuple[str, ...]:
    """Strip surrounding slashes off each root and drop empty entries."""
    return tuple(root.strip("/") for root in roots if root.strip("/"))


def _path_is_under_roots(path: str, roots: Sequence[str]) -> bool:
    """Return whether ``path`` equals or sits beneath any of ``roots``."""
    return any(path == root or path.startswith(f"{root}/") for root in roots)


_GITHUB_BLOB_CONCURRENCY = 8
_GITHUB_ARCHIVE_MAX_BYTES = 64 * 1024 * 1024
"""Largest compressed commit tarball downloaded before falling back to blob reads."""
_GITHUB_ARCHIVE_MAX_EXTRACTED_BYTES = 256 * 1024 * 1024
"""Largest total size of tree-matched archive members decoded from one tarball."""
_GITHUB_ARCHIVE_TIMEOUT_SECONDS = 30.0
"""Maximum concurrent GitHub blob/content calls during sync reads and writes."""

_GITHUB_TREE_CHUNK_SIZE = 128
"""Balance request count against GitHub create-tree timeouts (observed as 422)."""

_GITHUB_TREE_CHUNK_MAX_BYTES = 2 * 1024 * 1024
"""Cap the serialized payload per create-tree call.

Tree entries embed file content inline, so entry count alone does not bound
request size. A file whose inline entry alone exceeds the cap is uploaded
through the blob endpoint and referenced by SHA instead."""

_GITHUB_RETRY_BUDGET_SECONDS = 45.0
"""Maximum shared Retry-After delay budget for one GitHub export."""

_GITHUB_RATE_LIMIT_HEADER_NAMES = (
    "x-ratelimit-limit",
    "x-ratelimit-remaining",
    "x-ratelimit-used",
    "x-ratelimit-reset",
    "x-ratelimit-resource",
)
"""GitHub response headers retained in structured exporter error logs."""

_GITLAB_PAGE_SIZE = 100
"""GitLab REST page size used for workspace sync reads."""

_GITLAB_BLOB_CONCURRENCY = 8
"""Maximum concurrent GitLab blob calls during sync reads."""


@dataclass
class _GitHubRetryBudget:
    """Mutable Retry-After delay budget shared by one GitHub export."""

    remaining_seconds: float


@dataclass(frozen=True)
class _SizedGitTreeElement:
    """GitHub tree element with its serialized size cached."""

    element: InputGitTreeElement
    serialized_size_bytes: int


@dataclass(frozen=True)
class _GitHubTreeChunk:
    """Bounded create-tree request payload."""

    elements: tuple[InputGitTreeElement, ...]
    payload_size_bytes: int


def _git_blob_sha(content: str) -> str:
    """Return the Git blob object SHA for UTF-8 ``content``."""
    return _git_blob_sha_bytes(content.encode("utf-8"))


def _git_blob_sha_bytes(content: bytes) -> str:
    """Return the Git blob object SHA for raw ``content``."""
    framed_content = b"blob " + str(len(content)).encode() + b"\0" + content
    return hashlib.sha1(framed_content, usedforsecurity=False).hexdigest()


class _GitHubArchiveTooLargeError(Exception):
    """Raised when a commit tarball exceeds the download size cap."""


async def _download_github_archive(url: str) -> bytes:
    """Download a GitHub archive link, enforcing the compressed size cap."""
    async with httpx.AsyncClient(
        timeout=_GITHUB_ARCHIVE_TIMEOUT_SECONDS,
        follow_redirects=True,
    ) as client:
        async with client.stream("GET", url) as response:
            response.raise_for_status()
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > _GITHUB_ARCHIVE_MAX_BYTES:
                    raise _GitHubArchiveTooLargeError(
                        f"Archive exceeds {_GITHUB_ARCHIVE_MAX_BYTES} bytes"
                    )
                chunks.append(chunk)
    return b"".join(chunks)


def _verified_archive_texts(
    archive: bytes,
    blob_shas: Mapping[str, str],
) -> dict[str, str | None]:
    """Decode tarball members whose bytes hash to the commit tree's blob SHA.

    GitHub nests every member under a ``{owner}-{repo}-{sha}/`` directory.
    Members that are absent (``export-ignore``) or whose bytes differ from the
    tree blob (``export-subst``, LFS objects) are omitted, so callers read them
    through the blob API instead. Values are ``None`` for non-UTF-8 blobs.
    """
    texts: dict[str, str | None] = {}
    extracted_bytes = 0
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        for member in tar:
            if not member.isfile():
                continue
            _, _, path = member.name.partition("/")
            expected_sha = blob_shas.get(path)
            if expected_sha is None:
                continue
            extracted_bytes += member.size
            if extracted_bytes > _GITHUB_ARCHIVE_MAX_EXTRACTED_BYTES:
                break
            if (member_file := tar.extractfile(member)) is None:
                continue
            content = member_file.read()
            if _git_blob_sha_bytes(content) != expected_sha:
                continue
            try:
                texts[path] = content.decode("utf-8")
            except UnicodeDecodeError:
                texts[path] = None
    return texts


def _sized_git_tree_element(element: InputGitTreeElement) -> _SizedGitTreeElement:
    """Cache the element size used to enforce create-tree payload limits."""
    # PyGithub serializes this private identity with json.dumps. Keep that
    # dependency isolated here so preflight sizing serializes each entry once.
    serialized_size_bytes = len(json.dumps(element._identity).encode("utf-8"))
    return _SizedGitTreeElement(
        element=element,
        serialized_size_bytes=serialized_size_bytes,
    )


def _git_tree_envelope_size_bytes(base_tree_sha: str) -> int:
    """Return the create-tree payload size before elements are added."""
    return len(
        json.dumps(
            {
                "base_tree": base_tree_sha,
                "tree": [],
            }
        ).encode("utf-8")
    )


def _chunk_git_tree_elements(
    elements: Sequence[_SizedGitTreeElement],
    *,
    base_tree_sha: str,
) -> list[_GitHubTreeChunk]:
    """Pack tree elements under both entry-count and payload-size limits."""
    chunks: list[_GitHubTreeChunk] = []
    current_chunk: list[_SizedGitTreeElement] = []
    envelope_size_bytes = _git_tree_envelope_size_bytes(base_tree_sha)
    current_chunk_bytes = envelope_size_bytes

    for element in elements:
        separator_bytes = 2 if current_chunk else 0
        if current_chunk and (
            len(current_chunk) >= _GITHUB_TREE_CHUNK_SIZE
            or current_chunk_bytes + separator_bytes + element.serialized_size_bytes
            > _GITHUB_TREE_CHUNK_MAX_BYTES
        ):
            chunks.append(
                _GitHubTreeChunk(
                    elements=tuple(item.element for item in current_chunk),
                    payload_size_bytes=current_chunk_bytes,
                )
            )
            current_chunk = []
            current_chunk_bytes = envelope_size_bytes
            separator_bytes = 0
        current_chunk.append(element)
        current_chunk_bytes += separator_bytes + element.serialized_size_bytes

    if current_chunk:
        chunks.append(
            _GitHubTreeChunk(
                elements=tuple(item.element for item in current_chunk),
                payload_size_bytes=current_chunk_bytes,
            )
        )
    return chunks


async def _github_write_with_retry[T](
    call: Callable[[], T],
    *,
    budget: _GitHubRetryBudget,
) -> T:
    """Run a GitHub write call, honoring Retry-After within ``budget``.

    GitHub signals rate limiting with either 403 or 429. A nonpositive
    Retry-After is re-raised rather than retried so a persistent zero-delay
    response cannot spin without consuming budget, and a Retry-After larger
    than the remaining budget is re-raised rather than truncated — retrying
    before the requested delay elapses can extend secondary throttling.
    """
    # Lazy: keeps PyGithub out of non-GitHub workspace sync roles.
    from github.GithubException import GithubException

    while True:
        try:
            return await asyncio.to_thread(call)
        except GithubException as e:
            headers = {key.lower(): value for key, value in (e.headers or {}).items()}
            retry_after_header = headers.get("retry-after")
            if (
                e.status not in (403, 429)
                or retry_after_header is None
                or budget.remaining_seconds <= 0
            ):
                raise
            try:
                retry_after = float(retry_after_header)
            except (TypeError, ValueError):
                raise
            if retry_after <= 0 or retry_after > budget.remaining_seconds:
                raise
            budget.remaining_seconds -= retry_after
            await asyncio.sleep(retry_after)


_DATA_CENTER_PAGE_MAX = 100
"""Largest page read from Bitbucket Data Center in one request."""

_DATA_CENTER_TAG_COMMIT_CONCURRENCY = 8
"""Concurrent commit reads when dating Data Center tags."""


def _data_center_timestamp(milliseconds: int) -> str:
    """Convert a Data Center epoch-millisecond timestamp to ISO 8601."""
    return datetime.fromtimestamp(milliseconds / 1000, UTC).isoformat()


def _bitbucket_models[T: BaseModel](
    model: type[T], values: Sequence[JsonValue]
) -> list[T]:
    """Validate a Bitbucket page's values, reporting bad payloads as provider errors."""
    try:
        return [model.model_validate(value) for value in values]
    except PydanticValidationError as e:
        raise BitbucketError(f"Bitbucket returned an invalid {model.__name__}") from e


class BaseWorkspaceSyncTransport(BaseWorkspaceService):
    """Shared, provider-neutral helpers for workspace sync transports.

    The GitHub and GitLab transports differ in how they authenticate, list
    blobs, and write commits, but agree on which files a snapshot contains, how
    export inputs are validated, and what the generated PR/MR body says. Those
    provider-neutral pieces live here so both transports stay in lockstep.
    """

    # Used only by the standalone read phase, which has no pending mutations.
    release_read_session: bool = False

    async def _release_read_connection(self) -> None:
        if self.release_read_session:
            await self.session.commit()

    def _tag_entries[ModelT: BaseModel](
        self, model: type[ModelT], values: Sequence[JsonValue]
    ) -> list[ModelT]:
        """Validate a provider page's tag entries one by one, skipping bad ones."""
        entries: list[ModelT] = []
        for value in values:
            try:
                entries.append(model.model_validate(value))
            except PydanticValidationError:
                self.logger.warning(
                    "Skipping malformed tag entry", model=model.__name__
                )
        return entries

    def _build_tags(
        self, tags: Iterable[tuple[str, TagCommit | None]]
    ) -> list[GitTagInfo]:
        """Build tag entries from ``(name, commit)`` pairs.

        A single unusable tag (not pointing at a commit, undated, or with an
        unexpected name or SHA) is logged and skipped; it must not fail the
        whole listing.
        """
        result: list[GitTagInfo] = []
        for name, commit in tags:
            if commit is None:
                self.logger.warning(
                    "Skipping tag that does not point to a commit", tag=name
                )
            elif not commit.date:
                self.logger.warning("Skipping tag with no tag or commit date", tag=name)
            else:
                try:
                    result.append(
                        GitTagInfo(name=name, commit_sha=commit.sha, date=commit.date)
                    )
                except PydanticValidationError:
                    self.logger.warning(
                        "Skipping tag with an unexpected name or SHA", tag=name
                    )
        return result

    @staticmethod
    def _normalize_commit_message(files: dict[str, str], message: str) -> str:
        """Validate export inputs and return the stripped commit message."""
        if not files:
            raise ValueError("At least one file is required for workspace sync export")
        message = message.strip()
        if not message:
            raise ValueError("A non-empty commit message is required")
        return message

    @staticmethod
    async def _select_snapshot_files(
        *,
        blob_paths: Sequence[str],
        fetch_text: Callable[[str], Awaitable[str | None]],
        resource_filter: Callable[[str], bool] | None = None,
    ) -> dict[str, str]:
        """Decode the manifest and managed-resource blobs from a commit tree.

        ``blob_paths`` lists every blob path in the tree; ``fetch_text`` loads and
        UTF-8 decodes one path, returning ``None`` for binary blobs. The manifest
        (when present) selects the resource roots; only paths under those roots
        are read. Shared by the GitHub and GitLab readers, which differ only in
        how blobs are listed and fetched.
        """
        paths = set(blob_paths)

        async def fetch_path(path: str) -> tuple[str, str | None]:
            """Fetch ``path`` and preserve its identity through gather."""
            return path, await fetch_text(path)

        files: dict[str, str] = {}
        resource_roots = manifest_resource_roots(WorkspaceManifest())
        if MANIFEST_FILENAME in paths:
            manifest_content = await fetch_text(MANIFEST_FILENAME)
            if manifest_content is not None:
                files[MANIFEST_FILENAME] = manifest_content
                try:
                    manifest = workspace_manifest_from_json(
                        manifest_content, blob_paths=paths
                    )
                    resource_roots = manifest_resource_roots(manifest)
                except Exception:
                    pass

        # The package include file is the only other root-level file read; it
        # only exists in a managed resources source repository.
        resource_paths = [
            path
            for path in sorted(paths)
            if path != MANIFEST_FILENAME
            and (
                path == PACKAGE_INCLUDE_FILENAME
                or (
                    any(path.startswith(f"{root}/") for root in resource_roots)
                    and (resource_filter is None or resource_filter(path))
                )
            )
        ]
        for path, content in await asyncio.gather(
            *(fetch_path(path) for path in resource_paths)
        ):
            if content is not None:
                files[path] = content
        return files

    async def _sync_request_body(self) -> str:
        """Render the shared PR/MR description with workspace attribution."""
        workspace = await WorkspaceService(
            session=self.session,
            role=self.role,
        ).get_workspace(self.workspace_id)
        if workspace is None:
            raise TracecatNotFoundError("Workspace not found")

        current_user = None
        if self.role.user_id is not None:
            try:
                current_user = await self.session.get(User, self.role.user_id)
            except Exception:
                current_user = None

        published_by = current_user.email if current_user else "<unknown>"
        return (
            "Automated workspace sync from Tracecat\n\n"
            f"**Workspace:** {workspace.name}\n"
            f"**Published by:** {published_by}"
        )


class GitHubWorkspaceSyncTransport(BaseWorkspaceSyncTransport):
    """GitHub App transport for workspace sync."""

    service_name = "workspace_github_sync"

    async def read_files(
        self,
        *,
        url: GitUrl,
        ref: str,
        ref_kind: Literal["branch", "commit"] | None = None,
        resource_filter: Callable[[str], bool] | None = None,
    ) -> VcsTreeSnapshot:
        """Read the manifest and managed resource files at ``ref``.

        Resolves ``ref`` to a commit, walks its tree, and decodes every blob
        under the manifest's resource roots (plus the manifest itself) into a
        :class:`VcsTreeSnapshot`. Blobs that are not valid UTF-8 are skipped.
        """
        # Lazy: keeps PyGithub (via tracecat.vcs.github.app) out of non-GitHub sync roles.
        from github.GithubException import GithubException

        from tracecat.vcs.github.app import GitHubAppError, GitHubAppService

        gh_svc = GitHubAppService(session=self.session, role=self.role)
        gh = await gh_svc.get_github_client_for_repo(
            url, release_read_session=self.release_read_session
        )
        try:
            repo = await asyncio.to_thread(gh.get_repo, f"{url.org}/{url.repo}")
            if ref_kind == "branch":
                branch = await asyncio.to_thread(repo.get_branch, ref)
                ref = branch.commit.sha
            commit = await asyncio.to_thread(repo.get_commit, ref)
            # GitHub's git/trees endpoint keys off the tree SHA, not the commit
            # SHA; passing the commit SHA 404s for many repositories.
            tree_sha = commit.commit.tree.sha
            tree = await asyncio.to_thread(
                repo.get_git_tree,
                sha=tree_sha,
                recursive=True,
            )
            blob_shas = {
                item.path: item.sha
                for item in tree.tree
                if item.type == "blob" and item.path
            }
            archive_texts: dict[str, str | None] = {}
            # A filtered read wants a few files, so per-blob reads beat
            # downloading the whole commit archive.
            if resource_filter is None and is_feature_enabled(
                FeatureFlag.WORKSPACE_SYNC_GITHUB_ARCHIVE
            ):
                archive_texts = await self._read_archive_texts(
                    repo,
                    commit_sha=commit.sha,
                    blob_shas=blob_shas,
                )
            blob_semaphore = asyncio.Semaphore(_GITHUB_BLOB_CONCURRENCY)

            async def fetch_text(path: str) -> str | None:
                """Fetch a blob and decode it as UTF-8, or ``None`` if binary."""
                if path in archive_texts:
                    return archive_texts[path]
                async with blob_semaphore:
                    blob = await asyncio.to_thread(repo.get_git_blob, blob_shas[path])
                try:
                    return base64.b64decode(blob.content).decode("utf-8")
                except UnicodeDecodeError:
                    return None

            files = await self._select_snapshot_files(
                blob_paths=list(blob_shas),
                fetch_text=fetch_text,
                resource_filter=resource_filter,
            )
            return VcsTreeSnapshot(
                commit_sha=commit.sha,
                tree_sha=tree_sha,
                files=files,
                blob_paths=frozenset(blob_shas),
            )
        except GithubException as e:
            raise GitHubAppError(f"GitHub API error: {e.status} - {e.data}") from e
        finally:
            gh.close()

    async def _read_archive_texts(
        self,
        repo: Repository,
        *,
        commit_sha: str,
        blob_shas: Mapping[str, str],
    ) -> dict[str, str | None]:
        """Read tree-verified file texts from the commit tarball in one request.

        Returns an empty mapping when the archive cannot be used, so every
        path falls back to the per-blob API.
        """
        # Lazy: keeps PyGithub out of non-GitHub workspace sync roles.
        from github.GithubException import GithubException

        try:
            archive_url = await asyncio.to_thread(
                repo.get_archive_link, "tarball", commit_sha
            )
            archive = await _download_github_archive(archive_url)
            texts = await asyncio.to_thread(_verified_archive_texts, archive, blob_shas)
        except (
            GithubException,
            httpx.HTTPError,
            _GitHubArchiveTooLargeError,
            tarfile.TarError,
            OSError,
            EOFError,
        ) as e:
            self.logger.warning(
                "GitHub archive read failed; falling back to blob reads",
                commit_sha=commit_sha,
                error_type=type(e).__name__,
            )
            return {}
        self.logger.info(
            "Read GitHub archive for workspace sync",
            commit_sha=commit_sha,
            archive_bytes=len(archive),
            tree_blob_count=len(blob_shas),
            verified_file_count=len(texts),
        )
        return texts

    async def write_files(
        self,
        *,
        url: GitUrl,
        files: dict[str, str],
        message: str,
        branch: str,
        create_pr: bool,
        pr_base_branch: str | None = None,
        branch_start_ref: str | None = None,
        delete_missing_paths_under: Sequence[str] = (),
        expected_commit_sha: str | None = None,
        operation_id: uuid.UUID | None = None,
    ) -> CommitInfo:
        """Commit ``files`` to ``branch``, optionally opening a pull request.

        Creates ``branch`` off ``pr_base_branch`` (or the repo default) when it
        is missing, writes only the files whose content changed, and deletes any
        stale blobs under ``delete_missing_paths_under`` that are absent from
        ``files``. Returns a no-op :class:`CommitInfo` when nothing changed,
        reusing or opening a pull request when ``create_pr`` is set and the
        branch diverges from its base.
        """
        message = self._normalize_commit_message(files, message)

        # Lazy: keeps PyGithub (via tracecat.vcs.github.app) out of non-GitHub sync roles.
        from github.GithubException import GithubException
        from github.InputGitTreeElement import InputGitTreeElement

        from tracecat.vcs.github.app import GitHubAppError, GitHubAppService

        gh_svc = GitHubAppService(session=self.session, role=self.role)
        gh = await gh_svc.get_github_client_for_repo(
            url, release_read_session=self.release_read_session
        )
        github_stage = "resolve_repository"
        github_endpoint = "GET /repos/{owner}/{repo}"
        retry_budget = _GitHubRetryBudget(_GITHUB_RETRY_BUDGET_SECONDS)
        try:
            repo = await asyncio.to_thread(gh.get_repo, f"{url.org}/{url.repo}")
            github_stage = "prepare_branch"
            github_endpoint = "GET|POST /repos/{owner}/{repo}/branches|git/refs"
            base_branch_name = pr_base_branch or url.ref or repo.default_branch
            if create_pr and branch == base_branch_name:
                raise TracecatValidationError(
                    "create_pr exports must target a non-base branch"
                )
            base_branch = await asyncio.to_thread(repo.get_branch, base_branch_name)

            target_exists = True
            try:
                target_branch = await asyncio.to_thread(repo.get_branch, branch)
            except GithubException as e:
                if e.status != 404:
                    raise
                start_branch = (
                    await asyncio.to_thread(repo.get_branch, branch_start_ref)
                    if branch_start_ref and branch_start_ref != base_branch_name
                    else base_branch
                )
                if (
                    expected_commit_sha is not None
                    and start_branch.commit.sha != expected_commit_sha
                ):
                    raise SyncCommitConflictError(
                        "Base branch changed; create a new preview"
                    ) from None
                # Publish only the complete sync commit: an intermediate base-only
                # ref cannot pass operation-marker recovery after a failed write.
                target_exists = False
                target_branch = start_branch

            if (
                expected_commit_sha is not None
                and target_branch.commit.sha != expected_commit_sha
            ):
                raise SyncCommitConflictError(
                    "Target branch changed; create a new preview"
                )

            github_stage = "resolve_target_commit"
            github_endpoint = "GET /repos/{owner}/{repo}/git/commits/{sha}"
            target_commit = await asyncio.to_thread(
                repo.get_git_commit,
                target_branch.commit.sha,
            )
            github_stage = "read_target_tree"
            github_endpoint = "GET /repos/{owner}/{repo}/git/trees/{sha}"
            target_tree = await asyncio.to_thread(
                repo.get_git_tree,
                sha=target_commit.tree.sha,
                recursive=True,
            )
            if target_tree.truncated:
                changed_files = dict(files)
                stale_paths: set[str] = set()
                self.logger.warning(
                    "Skipping GitHub workspace sync stale-path deletion because "
                    "the recursive tree response was truncated",
                    tree_sha=target_commit.tree.sha,
                )
            else:
                target_blob_shas = {
                    item.path: item.sha
                    for item in target_tree.tree
                    if item.type == "blob" and item.path
                }
                changed_files = {
                    path: content
                    for path, content in files.items()
                    if target_blob_shas.get(path) != _git_blob_sha(content)
                }
                stale_paths = self._stale_paths_under_roots(
                    tree_entries=target_tree.tree,
                    files=files,
                    roots=delete_missing_paths_under,
                )

            pr_url: str | None = None
            pr_number: int | None = None
            pr_reused = False
            self.logger.info(
                "Prepared GitHub workspace sync changes",
                changed_file_count=len(changed_files),
                deleted_file_count=len(stale_paths),
            )
            if not changed_files and not stale_paths:
                github_stage = "reuse_pull_request"
                github_endpoint = "GET|POST /repos/{owner}/{repo}/compare|pulls"
                branch_has_commits = (
                    target_exists
                    and await self._branch_has_commits_between(
                        repo=repo,
                        base_branch_name=base_branch_name,
                        branch_name=branch,
                    )
                )
                if create_pr and branch_has_commits:
                    pr_url, pr_number, pr_reused = await self._upsert_pull_request(
                        repo=repo,
                        url=url,
                        title=message,
                        branch_name=branch,
                        base_branch_name=base_branch_name,
                    )
                return CommitInfo(
                    status=PushStatus.NO_OP,
                    sha=None,
                    ref=branch,
                    base_ref=base_branch_name,
                    pr_url=pr_url,
                    pr_number=pr_number,
                    pr_reused=pr_reused,
                    message="No changes detected; nothing to commit.",
                )

            sized_elements: list[_SizedGitTreeElement] = []
            max_inline_element_bytes = (
                _GITHUB_TREE_CHUNK_MAX_BYTES
                - _git_tree_envelope_size_bytes(target_commit.tree.sha)
            )
            for path, content in sorted(changed_files.items()):
                inline_element = _sized_git_tree_element(
                    InputGitTreeElement(
                        path=path,
                        mode="100644",
                        type="blob",
                        content=content,
                    )
                )
                if inline_element.serialized_size_bytes <= max_inline_element_bytes:
                    sized_elements.append(inline_element)
                    continue
                # Inline content above the chunk cap would recreate the
                # oversized-request failure the cap prevents; upload the blob
                # separately and reference its SHA in the tree instead.
                github_stage = "create_blob"
                github_endpoint = "POST /repos/{owner}/{repo}/git/blobs"
                blob = await _github_write_with_retry(
                    lambda content=content: repo.create_git_blob(content, "utf-8"),
                    budget=retry_budget,
                )
                sized_elements.append(
                    _sized_git_tree_element(
                        InputGitTreeElement(
                            path=path,
                            mode="100644",
                            type="blob",
                            sha=blob.sha,
                        )
                    )
                )
            sized_elements.extend(
                _sized_git_tree_element(
                    InputGitTreeElement(
                        path=path,
                        mode="100644",
                        type="blob",
                        sha=None,
                    )
                )
                for path in sorted(stale_paths)
            )
            element_chunks = _chunk_git_tree_elements(
                sized_elements,
                base_tree_sha=target_commit.tree.sha,
            )

            self.logger.info(
                "Creating GitHub workspace sync tree",
                tree_entry_count=len(sized_elements),
                tree_chunk_count=len(element_chunks),
                max_tree_payload_size_bytes=max(
                    chunk.payload_size_bytes for chunk in element_chunks
                ),
            )
            tree = target_commit.tree
            for chunk_index, chunk in enumerate(element_chunks, start=1):
                github_stage = "create_tree_chunk"
                github_endpoint = "POST /repos/{owner}/{repo}/git/trees"
                base_tree = tree
                chunk_elements = list(chunk.elements)
                tree = await _github_write_with_retry(
                    partial(
                        repo.create_git_tree,
                        chunk_elements,
                        base_tree=base_tree,
                    ),
                    budget=retry_budget,
                )
                self.logger.info(
                    "Created GitHub workspace sync tree chunk",
                    tree_chunk_index=chunk_index,
                    tree_chunk_count=len(element_chunks),
                    tree_entry_count=len(chunk.elements),
                    tree_payload_size_bytes=chunk.payload_size_bytes,
                    tree_sha=tree.sha,
                )

            github_stage = "create_commit"
            github_endpoint = "POST /repos/{owner}/{repo}/git/commits"
            commit = await _github_write_with_retry(
                lambda: repo.create_git_commit(
                    sync_commit_message(message, operation_id),
                    tree,
                    [target_commit],
                ),
                budget=retry_budget,
            )
            try:
                if expected_commit_sha is not None:
                    # updateRefs atomically checks beforeOid, unlike REST's
                    # fast-forward-only edit, which accepts an ancestor reset.
                    github_stage = "publish_guarded_ref"
                    github_endpoint = "POST /graphql updateRefs"
                    await _github_write_with_retry(
                        lambda: gh.requester.graphql_named_mutation(
                            "updateRefs",
                            {
                                "repositoryId": repo.node_id,
                                "refUpdates": [
                                    {
                                        "name": f"refs/heads/{branch}",
                                        "beforeOid": expected_commit_sha
                                        if target_exists
                                        else "0" * 40,
                                        "afterOid": commit.sha,
                                        "force": False,
                                    }
                                ],
                            },
                            "clientMutationId",
                        ),
                        budget=retry_budget,
                    )
                elif target_exists:
                    github_stage = "resolve_target_ref"
                    github_endpoint = "GET /repos/{owner}/{repo}/git/ref/heads/{branch}"
                    ref = await asyncio.to_thread(repo.get_git_ref, f"heads/{branch}")
                    github_stage = "update_target_ref"
                    github_endpoint = (
                        "PATCH /repos/{owner}/{repo}/git/refs/heads/{branch}"
                    )
                    await _github_write_with_retry(
                        lambda: ref.edit(sha=commit.sha), budget=retry_budget
                    )
                else:
                    github_stage = "create_target_ref"
                    github_endpoint = "POST /repos/{owner}/{repo}/git/refs"
                    await _github_write_with_retry(
                        lambda: repo.create_git_ref(
                            ref=f"refs/heads/{branch}", sha=commit.sha
                        ),
                        budget=retry_budget,
                    )
            except GithubException as e:
                already_published = False
                if expected_commit_sha is not None and e.status in {400, 404, 409, 422}:
                    # Repository rules can also reject publication. Only classify
                    # staleness when a fresh read proves a branch race.
                    try:
                        current = await asyncio.to_thread(repo.get_branch, branch)
                    except GithubException as read_error:
                        if read_error.status == 404 and target_exists:
                            raise SyncCommitConflictError(
                                "Target branch was deleted; create a new preview"
                            ) from e
                    else:
                        if current.commit.sha == commit.sha:
                            # A previous attempt may have published successfully
                            # before its acknowledgement was lost. The exact new
                            # OID proves this operation already performed the CAS.
                            already_published = True
                        elif (
                            not target_exists
                            or current.commit.sha != expected_commit_sha
                        ):
                            raise SyncCommitConflictError(
                                "Target branch changed; create a new preview"
                            ) from e
                if not already_published:
                    raise
            self.logger.info(
                "Updated GitHub workspace sync ref",
                tree_sha=tree.sha,
                commit_sha=commit.sha,
                ref=branch,
            )

            if create_pr:
                github_stage = "upsert_pull_request"
                github_endpoint = "GET|POST /repos/{owner}/{repo}/pulls"
                pr_url, pr_number, pr_reused = await self._upsert_pull_request(
                    repo=repo,
                    url=url,
                    title=message,
                    branch_name=branch,
                    base_branch_name=base_branch_name,
                )

            return CommitInfo(
                status=PushStatus.COMMITTED,
                sha=commit.sha,
                ref=branch,
                base_ref=base_branch_name,
                pr_url=pr_url,
                pr_number=pr_number,
                pr_reused=pr_reused,
                message="Committed workspace sync changes.",
            )
        except GithubException as e:
            headers = {key.lower(): value for key, value in (e.headers or {}).items()}
            self.logger.error(
                "GitHub workspace sync request failed",
                stage=github_stage,
                github_endpoint=github_endpoint,
                github_status=e.status,
                github_request_id=headers.get("x-github-request-id"),
                github_retry_after=headers.get("retry-after"),
                github_rate_limit_headers={
                    name: headers[name]
                    for name in _GITHUB_RATE_LIMIT_HEADER_NAMES
                    if name in headers
                },
            )
            raise GitHubAppError(f"GitHub API error: {e.status} - {e.data}") from e
        finally:
            gh.close()

    def _stale_paths_under_roots(
        self,
        *,
        tree_entries: Sequence[GitTreeElement],
        files: dict[str, str],
        roots: Sequence[str],
    ) -> set[str]:
        """Return managed blob paths in ``tree_entries`` no longer in ``files``.

        These are the stale files under ``roots`` that an export should delete so
        the branch mirrors the projected workspace exactly.
        """
        managed_roots = _normalized_roots(roots)
        if not managed_roots:
            return set()

        return {
            item.path
            for item in tree_entries
            if item.type == "blob"
            and item.path
            and item.path not in files
            and _path_is_under_roots(item.path, managed_roots)
        }

    async def list_commits(
        self,
        *,
        url: GitUrl,
        branch: str = "main",
        limit: int = 10,
    ) -> list[GitCommitInfo]:
        """Return up to ``limit`` most recent commits on ``branch``."""
        # Lazy: keeps PyGithub (via tracecat.vcs.github.app) out of non-GitHub sync roles.
        from github.GithubException import GithubException

        from tracecat.vcs.github.app import GitHubAppError, GitHubAppService

        gh_svc = GitHubAppService(session=self.session, role=self.role)
        gh = await gh_svc.get_github_client_for_repo(
            url, release_read_session=self.release_read_session
        )
        try:
            repo = await asyncio.to_thread(gh.get_repo, f"{url.org}/{url.repo}")
            commits_paginated = await asyncio.to_thread(repo.get_commits, sha=branch)
            raw_commits = await asyncio.to_thread(
                lambda: list(itertools.islice(commits_paginated, limit))
            )
            return [
                GitCommitInfo(
                    sha=commit.sha,
                    message=commit.commit.message,
                    author=commit.commit.author.name or "Unknown",
                    author_email=commit.commit.author.email or "",
                    date=commit.commit.author.date.isoformat(),
                    tags=[],
                )
                for commit in raw_commits
            ]
        except GithubException as e:
            raise GitHubAppError(f"GitHub API error: {e.status} - {e.data}") from e
        finally:
            gh.close()

    async def branch_exists(self, *, url: GitUrl, branch: str) -> bool:
        # Lazy: keeps PyGithub (via tracecat.vcs.github.app) out of non-GitHub sync roles.
        from github.GithubException import GithubException

        from tracecat.vcs.github.app import GitHubAppError, GitHubAppService

        gh_svc = GitHubAppService(session=self.session, role=self.role)
        gh = await gh_svc.get_github_client_for_repo(
            url, release_read_session=self.release_read_session
        )
        try:
            repo = await asyncio.to_thread(gh.get_repo, f"{url.org}/{url.repo}")
            try:
                await asyncio.to_thread(repo.get_branch, branch)
            except GithubException as exc:
                if exc.status == 404:
                    return False
                raise
            return True
        except GithubException as exc:
            raise GitHubAppError(
                f"GitHub API error: {exc.status} - {exc.data}"
            ) from exc
        finally:
            gh.close()

    async def list_branches(
        self,
        *,
        url: GitUrl,
        limit: int = 100,
    ) -> list[GitBranchInfo]:
        """Return up to ``limit`` branches, flagging the repository default."""
        # Lazy: keeps PyGithub (via tracecat.vcs.github.app) out of non-GitHub sync roles.
        from github.GithubException import GithubException

        from tracecat.vcs.github.app import GitHubAppError, GitHubAppService

        gh_svc = GitHubAppService(session=self.session, role=self.role)
        gh = await gh_svc.get_github_client_for_repo(
            url, release_read_session=self.release_read_session
        )
        try:
            repo = await asyncio.to_thread(gh.get_repo, f"{url.org}/{url.repo}")
            branches_paginated = await asyncio.to_thread(repo.get_branches)
            raw_branches = await asyncio.to_thread(
                lambda: list(itertools.islice(branches_paginated, limit))
            )
            names = [branch_obj.name for branch_obj in raw_branches]
            # Branches list alphabetically, so the default can fall past the limit.
            if names and repo.default_branch not in names:
                names = [repo.default_branch, *names[: limit - 1]]
            return [
                GitBranchInfo(name=name, is_default=name == repo.default_branch)
                for name in names
            ]
        except GithubException as e:
            raise GitHubAppError(f"GitHub API error: {e.status} - {e.data}") from e
        finally:
            gh.close()

    async def list_tags(
        self,
        *,
        url: GitUrl,
        limit: int = 100,
        cursor: str | None = None,
    ) -> tuple[list[GitTagInfo], str | None]:
        """Return one page of tags, newest tagged commit first.

        One GraphQL query reads the refs ordered by ``TAG_COMMIT_DATE`` along
        with their targets, so dates cost no extra requests. The cursor is
        GitHub's own ``endCursor``. GitHub caps a page at 100 refs.
        """
        if limit <= 0:
            return [], None
        # Lazy: keeps PyGithub (via tracecat.vcs.github.app) out of non-GitHub sync roles.
        from github.GithubException import GithubException

        from tracecat.vcs.github.app import GitHubAppError, GitHubAppService

        gh_svc = GitHubAppService(session=self.session, role=self.role)
        gh = await gh_svc.get_github_client_for_repo(
            url, release_read_session=self.release_read_session
        )
        variables = {
            "owner": url.org,
            "name": url.repo,
            "first": min(limit, TAG_PAGE_MAX),
            "after": cursor,
        }
        try:
            _headers, data = await asyncio.to_thread(
                gh.requester.graphql_query, GITHUB_LIST_TAGS_QUERY, variables
            )
        except GithubException as e:
            raise GitHubAppError(
                f"GitHub API error: {e.status} - {e.data}",
                status_code=github_upstream_status(e),
            ) from e
        finally:
            gh.close()
        try:
            response = GitHubTagRefsResponse.model_validate(data)
        except PydanticValidationError as e:
            raise GitHubAppError("GitHub returned an invalid tag response") from e
        repository = response.data.repository
        if repository is None:
            raise GitHubAppError("GitHub repository not found", status_code=404)
        tags = self._build_tags(
            (ref.name, github_tag_commit(ref.target)) for ref in repository.refs.nodes
        )
        page_info = repository.refs.pageInfo
        return tags, page_info.endCursor if page_info.hasNextPage else None

    async def create_tag(self, *, url: GitUrl, tag: str, sha: str) -> None:
        """Create a lightweight tag through the Git refs API."""
        # Lazy: keeps PyGithub (via tracecat.vcs.github.app) out of non-GitHub sync roles.
        from github.GithubException import GithubException

        from tracecat.vcs.github.app import GitHubAppError, GitHubAppService

        gh_svc = GitHubAppService(session=self.session, role=self.role)
        gh = await gh_svc.get_github_client_for_repo(url)
        try:
            repo = await asyncio.to_thread(gh.get_repo, f"{url.org}/{url.repo}")
            await asyncio.to_thread(repo.create_git_ref, f"refs/tags/{tag}", sha)
        except GithubException as e:
            raise GitHubAppError(
                f"GitHub API error: {e.status} - {e.data}",
                status_code=github_upstream_status(e),
            ) from e
        finally:
            gh.close()

    async def _upsert_pull_request(
        self,
        *,
        repo: Any,
        url: GitUrl,
        title: str,
        branch_name: str,
        base_branch_name: str,
    ) -> tuple[str | None, int | None, bool]:
        """Reuse or open the sync pull request for ``branch_name``.

        Returns ``(html_url, number, reused)``, where ``reused`` is ``True`` when
        an existing open pull request was found instead of created.
        """

        def _first_open_pull_request() -> Any | None:
            """Return the first open PR from ``branch_name`` into the base, if any."""
            pulls = repo.get_pulls(
                state="open",
                head=f"{url.org}:{branch_name}",
                base=base_branch_name,
            )
            return next(iter(pulls), None)

        existing_pr = await asyncio.to_thread(_first_open_pull_request)
        if existing_pr is not None:
            return existing_pr.html_url, existing_pr.number, True

        pr = await asyncio.to_thread(
            repo.create_pull,
            title=title,
            body=await self._sync_request_body(),
            head=branch_name,
            base=base_branch_name,
        )
        return pr.html_url, pr.number, False

    async def _branch_has_commits_between(
        self,
        *,
        repo: Any,
        base_branch_name: str,
        branch_name: str,
    ) -> bool:
        """Return whether ``branch_name`` is ahead of ``base_branch_name``."""
        comparison = await asyncio.to_thread(
            repo.compare,
            base_branch_name,
            branch_name,
        )
        return (getattr(comparison, "ahead_by", None) or 0) > 0


class GitLabWorkspaceSyncTransport(BaseWorkspaceSyncTransport):
    """GitLab token-backed transport with atomic Git publication."""

    service_name = "workspace_gitlab_sync"

    async def read_files(
        self,
        *,
        url: GitUrl,
        ref: str,
        ref_kind: Literal["branch", "commit"] | None = None,
        resource_filter: Callable[[str], bool] | None = None,
    ) -> VcsTreeSnapshot:
        """Read the manifest and managed resource files at ``ref``."""
        async with self._authed_client(url) as client:
            return await self._read_files_with_client(
                client=client,
                url=url,
                ref=f"refs/heads/{ref}" if ref_kind == "branch" else ref,
                resource_filter=resource_filter,
            )

    async def write_files(
        self,
        *,
        url: GitUrl,
        files: dict[str, str],
        message: str,
        branch: str,
        create_pr: bool,
        pr_base_branch: str | None = None,
        branch_start_ref: str | None = None,
        delete_missing_paths_under: Sequence[str] = (),
        expected_commit_sha: str | None = None,
        operation_id: uuid.UUID | None = None,
    ) -> CommitInfo:
        """Commit ``files`` to ``branch``, optionally opening a merge request."""
        message = self._normalize_commit_message(files, message)

        async with self._authed_client(url) as client:
            project_id = _gitlab_project_id(url)
            base_branch_name = pr_base_branch or url.ref
            if base_branch_name is None:
                project = await self._get_project(client=client, project_id=project_id)
                base_branch_name = project.default_branch or "main"
            if create_pr and branch == base_branch_name:
                raise TracecatValidationError(
                    "create_pr exports must target a non-base branch"
                )

            await self._get_branch(
                client=client,
                project_id=project_id,
                branch=base_branch_name,
            )
            target_exists = True
            try:
                await self._get_branch(
                    client=client,
                    project_id=project_id,
                    branch=branch,
                )
            except GitLabApiError as e:
                if e.status_code != 404:
                    raise
                target_exists = False

            current = await self._read_files_with_client(
                client=client,
                url=url,
                ref=f"refs/heads/{branch if target_exists else branch_start_ref or base_branch_name}",
            )
            if (
                expected_commit_sha is not None
                and current.commit_sha != expected_commit_sha
            ):
                raise SyncCommitConflictError(
                    "Target branch changed; create a new preview"
                )
            # Guarded writes create a missing branch atomically with their commit.
            # Legacy writes still create the branch here, pinned to the fetched SHA.
            if not target_exists and expected_commit_sha is None:
                await self._create_branch(
                    client=client,
                    project_id=project_id,
                    branch=branch,
                    ref=current.commit_sha,
                )
                target_exists = True
            current_blob_paths = current.blob_paths or frozenset(current.files)
            changed_files = {
                path: content
                for path, content in sorted(files.items())
                if current.files.get(path) != content
            }
            managed_roots = _normalized_roots(delete_missing_paths_under)
            stale_paths = {
                path
                for path in current_blob_paths
                if path not in files and _path_is_under_roots(path, managed_roots)
            }

            pr_url: str | None = None
            pr_number: int | None = None
            pr_reused = False
            if not changed_files and not stale_paths:
                branch_has_commits = (
                    target_exists
                    and await self._branch_has_commits_between(
                        client=client,
                        project_id=project_id,
                        base_branch_name=base_branch_name,
                        branch_name=branch,
                    )
                )
                if create_pr and branch_has_commits:
                    pr_url, pr_number, pr_reused = await self._upsert_merge_request(
                        client=client,
                        project_id=project_id,
                        title=message,
                        branch_name=branch,
                        base_branch_name=base_branch_name,
                    )
                return CommitInfo(
                    status=PushStatus.NO_OP,
                    sha=None,
                    ref=branch,
                    base_ref=base_branch_name,
                    pr_url=pr_url,
                    pr_number=pr_number,
                    pr_reused=pr_reused,
                    message="No changes detected; nothing to commit.",
                )

            actions: list[GitLabCommitAction] = []
            for path, content in sorted(changed_files.items()):
                actions.append(
                    {
                        "action": "update" if path in current_blob_paths else "create",
                        "file_path": path,
                        "content": content,
                    }
                )
            for path in sorted(stale_paths):
                actions.append({"action": "delete", "file_path": path})

            if expected_commit_sha is not None:
                commit_sha = await self._write_guarded_commit(
                    url=url,
                    parent=current.commit_sha,
                    branch=branch,
                    expected_head=current.commit_sha if target_exists else None,
                    files=changed_files,
                    deleted=stale_paths,
                    message=sync_commit_message(message, operation_id),
                )
            else:
                commit_payload: GitLabCreateCommitPayload = {
                    "branch": branch,
                    "commit_message": sync_commit_message(message, operation_id),
                    "actions": actions,
                }
                commit = await self._gitlab_model(
                    client,
                    "POST",
                    f"/projects/{project_id}/repository/commits",
                    model=GitLabCommit,
                    json=commit_payload,
                )
                commit_sha = commit.id

            if create_pr:
                pr_url, pr_number, pr_reused = await self._upsert_merge_request(
                    client=client,
                    project_id=project_id,
                    title=message,
                    branch_name=branch,
                    base_branch_name=base_branch_name,
                )

            return CommitInfo(
                status=PushStatus.COMMITTED,
                sha=commit_sha,
                ref=branch,
                base_ref=base_branch_name,
                pr_url=pr_url,
                pr_number=pr_number,
                pr_reused=pr_reused,
                message="Committed workspace sync changes.",
            )

    async def _write_guarded_commit(
        self,
        *,
        url: GitUrl,
        parent: str,
        branch: str,
        expected_head: str | None,
        files: dict[str, str],
        deleted: set[str],
        message: str,
    ) -> str:
        """Publish the prepared tree with a whole-branch compare-and-swap.

        GitLab's REST commits API guards individual files only. A native Git
        lease also rejects concurrent additions and edits outside those actions.
        """
        validate_path(f"{url.org}/{url.repo}", GitLabError)
        credentials = await self._credentials()
        remote = (
            f"{credentials.base_url}/"
            f"{quote(url.org, safe='/')}/{quote(url.repo, safe='')}.git"
        )
        with TemporaryDirectory() as directory:
            git = GitPlumbing(
                directory,
                credentials.token,
                credential_url=f"{credentials.base_url}/",
                error_type=GitLabError,
            )
            await git.initialize()
            await git.fetch(remote, parent, ref_kind="commit")
            sha = await git.commit(parent, files, deleted, message)
            if sha is None:
                raise GitLabError("Prepared GitLab changes produced no commit")
            try:
                await git.push_with_lease(remote, sha, branch, expected_head)
            except GitRefConflictError as exc:
                raise SyncCommitConflictError(str(exc)) from exc
            return sha

    async def list_commits(
        self,
        *,
        url: GitUrl,
        branch: str = "main",
        limit: int = 10,
    ) -> list[GitCommitInfo]:
        """Return up to ``limit`` most recent commits on ``branch``."""
        async with self._authed_client(url) as client:
            project_id = _gitlab_project_id(url)
            commits_params: GitLabListCommitsParams = {"ref_name": branch}
            raw_commits = await self._gitlab_list(
                client,
                f"/projects/{project_id}/repository/commits",
                model=GitLabCommit,
                params=commits_params,
                limit=limit,
            )
        return [
            GitCommitInfo(
                sha=commit.id,
                message=commit.message or commit.title or "",
                author=commit.author_name or "Unknown",
                author_email=commit.author_email or "",
                date=gitlab_commit_date(commit) or "",
                tags=[],
            )
            for commit in raw_commits
        ]

    async def branch_exists(self, *, url: GitUrl, branch: str) -> bool:
        async with self._authed_client(url) as client:
            try:
                await self._get_branch(
                    client=client, project_id=_gitlab_project_id(url), branch=branch
                )
            except GitLabApiError as exc:
                if exc.status_code == 404:
                    # Project metadata can be visible without repository access.
                    # Only classify absence after a repository-scoped read succeeds.
                    await self._gitlab_response(
                        client,
                        "GET",
                        f"/projects/{_gitlab_project_id(url)}/repository/branches",
                        params={"per_page": 1},
                    )
                    return False
                raise
            return True

    async def list_branches(
        self,
        *,
        url: GitUrl,
        limit: int = 100,
    ) -> list[GitBranchInfo]:
        """Return up to ``limit`` branches, flagging the repository default."""
        async with self._authed_client(url) as client:
            return await self._list_branches_with_client(
                client=client,
                url=url,
                limit=limit,
            )

    async def list_tags(
        self,
        *,
        url: GitUrl,
        limit: int = 100,
        cursor: str | None = None,
    ) -> tuple[list[GitTagInfo], str | None]:
        """Return one page of tags, most recently updated first.

        Annotated tags carry GitLab's tag ``created_at``; lightweight tags fall
        back to the commit date that :meth:`list_commits` reports. The cursor
        carries GitLab's ``x-next-page`` page number.
        """
        if limit <= 0:
            return [], None
        per_page = min(limit, TAG_PAGE_MAX)
        page = decode_tag_cursor(cursor, page_size=per_page, first=1)
        async with self._authed_client(url) as client:
            tags_params: GitLabListTagsParams = {"order_by": "updated", "sort": "desc"}
            values, next_header = await self._gitlab_page(
                client,
                f"/projects/{_gitlab_project_id(url)}/repository/tags",
                params=tags_params,
                page=page,
                per_page=per_page,
            )
        tags = self._build_tags(
            (tag.name, gitlab_tag_commit(tag))
            for tag in self._tag_entries(GitLabTag, values)
        )
        next_page = _gitlab_next_page(next_header)
        if next_page is None:
            return tags, None
        try:
            return tags, encode_tag_cursor(next_page, per_page)
        except PydanticValidationError as e:
            # An out-of-range x-next-page is a bad provider response, not a 500.
            raise GitLabError("GitLab pagination response was invalid") from e

    async def create_tag(self, *, url: GitUrl, tag: str, sha: str) -> None:
        """Create a lightweight tag through the repository tags API."""
        async with self._authed_client(url) as client:
            await self._gitlab_json(
                client,
                "POST",
                f"/projects/{_gitlab_project_id(url)}/repository/tags",
                json={"tag_name": tag, "ref": sha},
            )

    async def _credentials(self) -> GitLabTokenCredentials:
        """Load organization GitLab token credentials."""
        return await GitLabTokenService(
            session=self.session,
            role=self.role,
        ).get_gitlab_token_credentials()

    def _client(self, credentials: GitLabTokenCredentials) -> httpx.AsyncClient:
        """Build an authenticated GitLab REST API client."""
        return httpx.AsyncClient(
            base_url=f"{credentials.base_url}/api/v4",
            headers={"PRIVATE-TOKEN": credentials.token.get_secret_value()},
            timeout=30.0,
        )

    @asynccontextmanager
    async def _authed_client(self, url: GitUrl) -> AsyncIterator[httpx.AsyncClient]:
        """Yield an authenticated client, asserting the repo lives on the instance.

        The API host comes from the organization GitLab connection's ``base_url``
        while the project path comes from the workspace ``git_repo_url``. Guarding
        that they reference the same host prevents a workspace URL from silently
        resolving against a different GitLab instance than the one the token
        authenticates to.

        Dedicated SSH host aliases (for example ``ssh.gitlab.example.test`` or
        ``altssh.gitlab.com``) are allowed as subdomains of the configured
        instance host, and ports are ignored so custom SSH ports still match.
        """
        credentials = await self._credentials()
        await self._release_read_connection()
        expected_host = _gitlab_instance_host(credentials.base_url)
        repo_host = _gitlab_instance_host(url.host)
        if expected_host and not (
            repo_host == expected_host or repo_host.endswith(f".{expected_host}")
        ):
            raise TracecatValidationError(
                f"Workspace repository host '{url.host}' does not match the "
                f"configured GitLab instance '{expected_host}'. Update the "
                "workspace Git URL or the organization GitLab connection so they "
                "reference the same host."
            )
        async with self._client(credentials) as client:
            yield client

    async def _read_files_with_client(
        self,
        *,
        client: httpx.AsyncClient,
        url: GitUrl,
        ref: str,
        resource_filter: Callable[[str], bool] | None = None,
    ) -> VcsTreeSnapshot:
        """Read workspace sync files with an existing GitLab client."""
        project_id = _gitlab_project_id(url)
        commit = await self._gitlab_model(
            client,
            "GET",
            f"/projects/{project_id}/repository/commits/{quote(ref, safe='')}",
            model=GitLabCommit,
        )
        commit_sha = commit.id

        tree_params: GitLabTreeParams = {"recursive": "true", "ref": commit_sha}
        tree_entries = await self._gitlab_list(
            client,
            f"/projects/{project_id}/repository/tree",
            model=GitLabTreeEntry,
            params=tree_params,
        )
        blob_shas = {
            entry.path: entry.id for entry in tree_entries if entry.type == "blob"
        }
        blob_semaphore = asyncio.Semaphore(_GITLAB_BLOB_CONCURRENCY)

        async def fetch_text(path: str) -> str | None:
            """Fetch a blob raw payload and decode it as UTF-8."""
            async with blob_semaphore:
                response = await self._gitlab_response(
                    client,
                    "GET",
                    f"/projects/{project_id}/repository/blobs/{quote(blob_shas[path], safe='')}/raw",
                )
            try:
                return response.content.decode("utf-8")
            except UnicodeDecodeError:
                return None

        files = await self._select_snapshot_files(
            blob_paths=list(blob_shas),
            fetch_text=fetch_text,
            resource_filter=resource_filter,
        )
        return VcsTreeSnapshot(
            commit_sha=commit_sha,
            tree_sha=None,
            files=files,
            blob_paths=frozenset(blob_shas),
        )

    async def _list_branches_with_client(
        self,
        *,
        client: httpx.AsyncClient,
        url: GitUrl,
        limit: int | None,
    ) -> list[GitBranchInfo]:
        """List branches using an existing GitLab client."""
        project_id = _gitlab_project_id(url)
        branch_path = f"/projects/{project_id}/repository/branches"
        raw_branches = await self._gitlab_branches_including_default(
            client,
            branch_path,
            limit=limit,
        )
        return [
            GitBranchInfo(name=branch.name, is_default=branch.default)
            for branch in raw_branches
        ]

    async def _get_branch(
        self,
        *,
        client: httpx.AsyncClient,
        project_id: str,
        branch: str,
    ) -> GitLabBranch:
        """Return a GitLab branch object or raise a structured API error."""
        return await self._gitlab_model(
            client,
            "GET",
            f"/projects/{project_id}/repository/branches/{quote(branch, safe='')}",
            model=GitLabBranch,
        )

    async def _get_project(
        self,
        *,
        client: httpx.AsyncClient,
        project_id: str,
    ) -> GitLabProject:
        """Return a GitLab project object or raise a structured API error."""
        return await self._gitlab_model(
            client,
            "GET",
            f"/projects/{project_id}",
            model=GitLabProject,
        )

    async def _create_branch(
        self,
        *,
        client: httpx.AsyncClient,
        project_id: str,
        branch: str,
        ref: str,
    ) -> None:
        """Create ``branch`` from ``ref``."""
        create_branch_params: GitLabCreateBranchParams = {"branch": branch, "ref": ref}
        await self._gitlab_json(
            client,
            "POST",
            f"/projects/{project_id}/repository/branches",
            params=create_branch_params,
        )

    async def _gitlab_branches_including_default(
        self,
        client: httpx.AsyncClient,
        path: str,
        *,
        limit: int | None,
    ) -> list[GitLabBranch]:
        """Collect branches, continuing past ``limit`` until the default is known."""
        if limit is not None and limit <= 0:
            return []

        branches: list[GitLabBranch] = []
        default_branch: GitLabBranch | None = None
        page = 1
        while True:
            response = await self._gitlab_response(
                client,
                "GET",
                path,
                params={"page": page, "per_page": _GITLAB_PAGE_SIZE},
            )
            data = self._json(response)
            if not isinstance(data, list):
                raise GitLabError("GitLab list response was invalid")
            try:
                page_branches = [GitLabBranch.model_validate(item) for item in data]
            except PydanticValidationError as e:
                raise GitLabError("GitLab list response was invalid") from e

            if default_branch is None:
                default_branch = next(
                    (branch for branch in page_branches if branch.default),
                    None,
                )

            if limit is None:
                branches.extend(page_branches)
            else:
                remaining = limit - len(branches)
                if remaining > 0:
                    branches.extend(page_branches[:remaining])

            next_page = response.headers.get("x-next-page")
            if limit is not None and len(branches) >= limit and default_branch:
                break
            if not next_page:
                break
            try:
                page = int(next_page)
            except ValueError as e:
                raise GitLabError("GitLab pagination response was invalid") from e

        if (
            limit is not None
            and default_branch is not None
            and all(branch.name != default_branch.name for branch in branches)
        ):
            branches = [*branches[: limit - 1], default_branch]
        return branches

    async def _upsert_merge_request(
        self,
        *,
        client: httpx.AsyncClient,
        project_id: str,
        title: str,
        branch_name: str,
        base_branch_name: str,
    ) -> tuple[str | None, int | None, bool]:
        """Reuse or open the sync merge request for ``branch_name``."""
        list_mr_params: GitLabListMergeRequestsParams = {
            "state": "opened",
            "source_branch": branch_name,
            "target_branch": base_branch_name,
        }
        existing = await self._gitlab_list(
            client,
            f"/projects/{project_id}/merge_requests",
            model=GitLabMergeRequest,
            params=list_mr_params,
            limit=1,
        )
        if existing:
            mr = existing[0]
            return mr.web_url, mr.iid, True

        create_mr_payload: GitLabCreateMergeRequestPayload = {
            "source_branch": branch_name,
            "target_branch": base_branch_name,
            "title": title,
            "description": await self._sync_request_body(),
        }
        mr = await self._gitlab_model(
            client,
            "POST",
            f"/projects/{project_id}/merge_requests",
            model=GitLabMergeRequest,
            json=create_mr_payload,
        )
        return mr.web_url, mr.iid, False

    async def _branch_has_commits_between(
        self,
        *,
        client: httpx.AsyncClient,
        project_id: str,
        base_branch_name: str,
        branch_name: str,
    ) -> bool:
        """Return whether ``branch_name`` is ahead of ``base_branch_name``."""
        compare_params: GitLabCompareParams = {
            "from": base_branch_name,
            "to": branch_name,
        }
        comparison = await self._gitlab_model(
            client,
            "GET",
            f"/projects/{project_id}/repository/compare",
            model=GitLabCompareResult,
            params=compare_params,
        )
        return bool(comparison.commits)

    async def _gitlab_list[ModelT: BaseModel](
        self,
        client: httpx.AsyncClient,
        path: str,
        *,
        model: type[ModelT],
        params: Mapping[str, Any] | None = None,
        limit: int | None = None,
    ) -> list[ModelT]:
        """Collect and validate a paginated GitLab list response."""
        results: list[ModelT] = []
        page = 1
        while True:
            values, next_header = await self._gitlab_page(
                client,
                path,
                params=params,
                page=page,
                per_page=_GITLAB_PAGE_SIZE,
            )
            try:
                results.extend(model.model_validate(value) for value in values)
            except PydanticValidationError as e:
                raise GitLabError("GitLab list response was invalid") from e
            if limit is not None and len(results) >= limit:
                return results[:limit]
            next_page = _gitlab_next_page(next_header)
            if next_page is None:
                return results
            page = next_page

    async def _gitlab_page(
        self,
        client: httpx.AsyncClient,
        path: str,
        *,
        params: Mapping[str, Any] | None,
        page: int,
        per_page: int,
    ) -> tuple[list[JsonValue], str | None]:
        """Read one page of a GitLab list: its raw items and ``x-next-page``.

        The header is returned unparsed so callers only parse it when they need
        another page; see :func:`_gitlab_next_page`.
        """
        response = await self._gitlab_response(
            client,
            "GET",
            path,
            params={**(params or {}), "page": page, "per_page": per_page},
        )
        data = self._json(response)
        if not isinstance(data, list):
            raise GitLabError("GitLab list response was invalid")
        return data, response.headers.get("x-next-page")

    async def _gitlab_model[ModelT: BaseModel](
        self,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        *,
        model: type[ModelT],
        **kwargs: Any,
    ) -> ModelT:
        """Return a GitLab JSON response validated against ``model``."""
        data = await self._gitlab_json(client, method, path, **kwargs)
        if not isinstance(data, dict):
            raise GitLabError(f"GitLab {model.__name__} response was invalid")
        try:
            return model.model_validate(data)
        except PydanticValidationError as e:
            raise GitLabError(f"GitLab {model.__name__} response was invalid") from e

    async def _gitlab_json(
        self,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        **kwargs: Any,
    ) -> Any:
        """Return a decoded GitLab JSON response."""
        response = await self._gitlab_response(client, method, path, **kwargs)
        if response.status_code == 204 or not response.content:
            return None
        return self._json(response)

    async def _gitlab_response(
        self,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        **kwargs: Any,
    ) -> httpx.Response:
        """Return a GitLab response, raising structured API errors."""
        try:
            response = await client.request(method, path, **kwargs)
        except httpx.HTTPError as e:
            raise GitLabError(f"GitLab API request failed: {str(e)}") from e
        if response.status_code >= 400:
            message = _gitlab_error_message(response)
            raise GitLabApiError(
                f"GitLab API error: {response.status_code} - {message}",
                status_code=response.status_code,
                detail={"status_code": response.status_code, "message": message},
            )
        return response

    def _json(self, response: httpx.Response) -> Any:
        """Decode a GitLab JSON response."""
        try:
            return response.json()
        except ValueError as e:
            raise GitLabError("GitLab response was not valid JSON") from e


def _gitlab_instance_host(value: str) -> str:
    """Return the lowercased hostname for a GitLab URL or bare host."""
    parsed = urlparse(value if "://" in value else f"//{value}")
    return (parsed.hostname or "").lower()


def _gitlab_project_id(url: GitUrl) -> str:
    """Return GitLab's URL-encoded ``namespace/project`` identifier."""
    return quote(f"{url.org}/{url.repo}", safe="")


def _gitlab_next_page(header: str | None) -> int | None:
    """Parse GitLab's ``x-next-page`` header; empty means the last page."""
    if not header:
        return None
    try:
        page = int(header)
    except ValueError as e:
        raise GitLabError("GitLab pagination response was invalid") from e
    if page < 1:
        raise GitLabError("GitLab pagination response was invalid")
    return page


def _gitlab_error_message(response: httpx.Response) -> str:
    """Extract a readable GitLab error without branching on error strings."""
    try:
        payload = response.json()
    except ValueError:
        return response.text[:500]
    if isinstance(payload, dict):
        message = payload.get("message") or payload.get("error_description")
        if isinstance(message, str):
            return message
        if isinstance(message, dict):
            return str(message)
    return str(payload)


class BitbucketWorkspaceSyncTransport(BaseWorkspaceSyncTransport):
    """Bitbucket Cloud API tokens, Git commits, and REST pull requests."""

    service_name = "workspace_bitbucket_sync"

    @asynccontextmanager
    async def _connection(
        self, url: GitUrl
    ) -> AsyncIterator[tuple[httpx.AsyncClient, BitbucketGit, str]]:
        path = repository_path(url)
        credentials = await BitbucketTokenService(
            session=self.session, role=self.role
        ).get_bitbucket_token_credentials()
        await self._release_read_connection()
        with TemporaryDirectory(prefix="tracecat-bitbucket-") as directory:
            git = BitbucketGit(directory, credentials.token)
            await git.initialize()
            async with httpx.AsyncClient(
                base_url="https://api.bitbucket.org/2.0/",
                auth=httpx.BasicAuth(
                    credentials.email, credentials.token.get_secret_value()
                ),
                timeout=30,
                follow_redirects=False,
            ) as client:
                yield client, git, f"repositories/{path}"

    async def _request(
        self,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
        body: Mapping[str, object] | None = None,
    ) -> httpx.Response:
        # Pagination links are remote input: never send credentials to another origin.
        target = client.base_url.join(path)
        if (
            target.scheme != "https"
            or target.host != "api.bitbucket.org"
            or target.port not in {None, 443}
            or not target.path.startswith("/2.0/repositories/")
        ):
            raise BitbucketError("Invalid Bitbucket Cloud API URL")
        try:
            response = await client.request(method, target, params=params, json=body)
        except httpx.HTTPError as e:
            self.logger.warning(
                "Bitbucket Cloud API request failed", error_type=type(e).__name__
            )
            # The exception text can name the host; keep it out of the user message.
            raise BitbucketTransportError(
                "Bitbucket Cloud API request failed: could not reach Bitbucket."
            ) from e
        if not response.is_success:
            raise BitbucketError(
                f"Bitbucket Cloud API request failed (HTTP {response.status_code}). Check token permissions and repository access.",
                status_code=response.status_code,
            )
        return response

    async def _model[T: BaseModel](
        self, client: httpx.AsyncClient, path: str, model: type[T]
    ) -> T:
        response = await self._request(client, "GET", path)
        try:
            return model.model_validate_json(response.content)
        except PydanticValidationError as e:
            raise BitbucketError(
                f"Bitbucket returned an invalid {model.__name__}"
            ) from e

    async def _list[T: BaseModel](
        self,
        client: httpx.AsyncClient,
        path: str,
        model: type[T],
        *,
        limit: int,
        params: Mapping[str, str | int] | None = None,
    ) -> list[T]:
        results: list[T] = []
        seen: set[str] = set()
        while path and len(results) < limit:
            if path in seen:
                raise BitbucketError("Invalid Bitbucket pagination loop")
            seen.add(path)
            values, next_path = await self._cloud_page(client, path, params=params)
            results.extend(_bitbucket_models(model, values))
            path = next_path or ""
            params = None
        return results[:limit]

    async def _cloud_page(
        self,
        client: httpx.AsyncClient,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
    ) -> tuple[list[JsonValue], str | None]:
        """Read one page of a Cloud listing: its raw values and ``next`` link.

        Data Center pages by start offset and overrides this to fail loudly;
        it uses :meth:`BitbucketDataCenterWorkspaceSyncTransport._page_at`.
        """
        response = await self._request(client, "GET", path, params=params)
        try:
            page = BitbucketPage[JsonValue].model_validate_json(response.content)
        except PydanticValidationError as e:
            raise BitbucketError("Bitbucket returned an invalid page") from e
        return page.values, page.next

    async def branch_exists(self, *, url: GitUrl, branch: str) -> bool:
        async with self._connection(url) as (client, git, _path):
            return await git.branch_exists(self._git_remote(url, client), branch)

    async def list_branches(
        self, *, url: GitUrl, limit: int = 100
    ) -> list[GitBranchInfo]:
        if limit <= 0:
            return []
        async with self._connection(url) as (client, _git, path):
            repo = await self._model(client, path, BitbucketRepository)
            branches = await self._list(
                client,
                f"{path}/refs/branches",
                BitbucketBranch,
                limit=limit,
                params={"pagelen": 100},
            )
            if repo.mainbranch and all(
                b.name != repo.mainbranch.name for b in branches
            ):
                branches = [repo.mainbranch, *branches[: limit - 1]]
            return [
                GitBranchInfo(
                    name=b.name,
                    is_default=bool(repo.mainbranch and b.name == repo.mainbranch.name),
                )
                for b in branches
            ]

    async def list_commits(
        self, *, url: GitUrl, branch: str = "main", limit: int = 10
    ) -> list[GitCommitInfo]:
        if limit <= 0:
            return []
        async with self._connection(url) as (client, _git, path):
            commits = await self._list(
                client,
                f"{path}/commits/{quote(branch, safe='')}",
                BitbucketCommit,
                limit=limit,
                params={"pagelen": min(limit, 100)},
            )
            result: list[GitCommitInfo] = []
            for commit in commits:
                name, email = parseaddr(commit.author.raw)
                result.append(
                    GitCommitInfo(
                        sha=commit.hash,
                        message=commit.message,
                        author=name or commit.author.raw,
                        author_email=email,
                        date=commit.date,
                    )
                )
            return result

    async def list_tags(
        self, *, url: GitUrl, limit: int = 100, cursor: str | None = None
    ) -> tuple[list[GitTagInfo], str | None]:
        """Return one page of tags, newest target commit first.

        Uses the tag's own ``date`` when Bitbucket has one (annotated tags),
        otherwise the target commit's ``date``. The cursor carries the page
        number, never Bitbucket's ``next`` URL, so a caller cannot point the
        organization's credentials at another repository.
        """
        if limit <= 0:
            return [], None
        pagelen = min(limit, TAG_PAGE_MAX)
        page = decode_tag_cursor(cursor, page_size=pagelen, first=1)
        async with self._connection(url) as (client, _git, path):
            values, next_link = await self._cloud_page(
                client,
                f"{path}/refs/tags",
                params={"pagelen": pagelen, "page": page, "sort": "-target.date"},
            )
        tags = self._build_tags(
            (tag.name, bitbucket_tag_commit(tag))
            for tag in self._tag_entries(BitbucketTag, values)
        )
        next_cursor = encode_tag_cursor(page + 1, pagelen) if next_link else None
        return tags, next_cursor

    async def create_tag(self, *, url: GitUrl, tag: str, sha: str) -> None:
        """Create a lightweight tag through the refs API."""
        async with self._connection(url) as (client, _git, path):
            await self._request(
                client,
                "POST",
                f"{path}/refs/tags",
                body={"name": tag, "target": {"hash": sha}},
            )

    def _git_remote(self, url: GitUrl, client: httpx.AsyncClient) -> str:
        return f"https://bitbucket.org/{repository_path(url)}.git"

    async def read_files(
        self,
        *,
        url: GitUrl,
        ref: str,
        ref_kind: Literal["branch", "commit"] | None = None,
        resource_filter: Callable[[str], bool] | None = None,
    ) -> VcsTreeSnapshot:
        async with self._connection(url) as (client, git, _path):
            sha = await git.fetch(self._git_remote(url, client), ref, ref_kind=ref_kind)
            entries = await git.entries(sha)
            # Bound subprocesses when the shared selector gathers all managed files.
            semaphore = asyncio.Semaphore(8)

            async def fetch_text(path: str) -> str | None:
                async with semaphore:
                    content = await git.run("cat-file", "blob", entries[path].sha)
                try:
                    return content.decode("utf-8")
                except UnicodeDecodeError:
                    return None

            files = await self._select_snapshot_files(
                blob_paths=list(entries),
                fetch_text=fetch_text,
                resource_filter=resource_filter,
            )
            tree = (await git.run("rev-parse", f"{sha}^{{tree}}")).decode().strip()
            return VcsTreeSnapshot(
                commit_sha=sha,
                tree_sha=tree,
                files=files,
                blob_paths=frozenset(entries),
            )

    async def write_files(
        self,
        *,
        url: GitUrl,
        files: dict[str, str],
        message: str,
        branch: str,
        create_pr: bool,
        pr_base_branch: str | None = None,
        branch_start_ref: str | None = None,
        delete_missing_paths_under: Sequence[str] = (),
        expected_commit_sha: str | None = None,
        operation_id: uuid.UUID | None = None,
    ) -> CommitInfo:
        message = self._normalize_commit_message(files, message)
        async with self._connection(url) as (client, git, path):
            repo = await self._model(client, path, BitbucketRepository)
            if not repo.mainbranch:
                raise BitbucketError(
                    "Initialize the Bitbucket repository with a commit before syncing"
                )
            base = pr_base_branch or url.ref or repo.mainbranch.name
            await git.run("check-ref-format", f"refs/heads/{branch}")
            await git.run("check-ref-format", f"refs/heads/{base}")
            if create_pr and branch == base:
                raise TracecatValidationError(
                    "The sync branch must differ from the pull request base branch"
                )
            # A filtered branch list distinguishes absence from permission/network failures.
            branches = await self._list(
                client,
                f"{path}/refs/branches",
                BitbucketBranch,
                limit=1,
                params={"q": f"name={json.dumps(branch)}", "pagelen": 1},
            )
            remote = f"https://bitbucket.org/{repository_path(url)}.git"
            parent = await git.fetch(
                remote,
                branch if branches else branch_start_ref or base,
                ref_kind="branch",
            )
            if expected_commit_sha is not None and parent != expected_commit_sha:
                raise SyncCommitConflictError(
                    "Target branch changed; create a new preview"
                )
            entries = await git.entries(parent)
            roots = _normalized_roots(delete_missing_paths_under)
            deleted = {
                p for p in entries if p not in files and _path_is_under_roots(p, roots)
            }
            sha = await git.commit(
                parent, files, deleted, sync_commit_message(message, operation_id)
            )
            if sha:
                if expected_commit_sha is not None:
                    try:
                        await git.push_with_lease(
                            remote, sha, branch, parent if branches else None
                        )
                    except GitRefConflictError as exc:
                        raise SyncCommitConflictError(str(exc)) from exc
                else:
                    await git.push(remote, sha, branch)
            info = CommitInfo(
                status=PushStatus.COMMITTED if sha else PushStatus.NO_OP,
                sha=sha,
                ref=branch,
                base_ref=base,
                message=message,
            )
            if create_pr and (sha or branches):
                # Retrying after PR creation failed must recover without another commit.
                ahead = await self._list(
                    client,
                    f"{path}/commits/{quote(branch, safe='')}",
                    BitbucketCommit,
                    limit=1,
                    params={"exclude": base, "pagelen": 1},
                )
                if ahead:
                    pr_url, pr_number, pr_reused = await self._upsert_pull_request(
                        client, path, branch, base, message
                    )
                    info = replace(
                        info, pr_url=pr_url, pr_number=pr_number, pr_reused=pr_reused
                    )
            return info

    async def _upsert_pull_request(
        self, client: httpx.AsyncClient, path: str, branch: str, base: str, title: str
    ) -> tuple[str, int, bool]:
        query = (
            f"source.branch.name={json.dumps(branch)} AND destination.branch.name={json.dumps(base)} "
            f"AND source.repository.full_name={json.dumps(path.removeprefix('repositories/'))}"
        )
        existing = await self._list(
            client,
            f"{path}/pullrequests",
            BitbucketPullRequest,
            limit=1,
            params={"state": "OPEN", "q": query, "pagelen": 1},
        )
        if existing:
            pr = existing[0]
            return pr.links.html.href, pr.id, True
        response = await self._request(
            client,
            "POST",
            f"{path}/pullrequests",
            body={
                "title": title.splitlines()[0],
                "description": await self._sync_request_body(),
                "source": {"branch": {"name": branch}},
                "destination": {"branch": {"name": base}},
            },
        )
        pr = BitbucketPullRequest.model_validate_json(response.content)
        return pr.links.html.href, pr.id, False


class BitbucketDataCenterWorkspaceSyncTransport(BitbucketWorkspaceSyncTransport):
    """Data Center REST adapter with the same isolated Git/snapshot implementation."""

    service_name = "workspace_bitbucket_data_center_sync"

    @asynccontextmanager
    async def _connection(
        self, url: GitUrl
    ) -> AsyncIterator[tuple[httpx.AsyncClient, BitbucketGit, str]]:
        credentials = await BitbucketDataCenterTokenService(
            session=self.session, role=self.role
        ).get_bitbucket_data_center_token_credentials()
        await self._release_read_connection()
        base = httpx.URL(credentials.base_url + "/")
        if url.host.lower() != base.host.lower() or any(
            not re.fullmatch(r"[A-Za-z0-9_~][A-Za-z0-9_.~-]*", part)
            or part in {".", ".."}
            for part in (url.org, url.repo)
        ):
            raise BitbucketError(
                "Repository must match the configured Data Center instance and project/repository path"
            )
        with TemporaryDirectory(prefix="tracecat-bitbucket-dc-") as directory:
            git = BitbucketGit(
                directory, credentials.token, credential_url=str(base), bearer=True
            )
            await git.initialize()
            async with httpx.AsyncClient(
                base_url=base.join("rest/api/1.0/"),
                headers={
                    "Authorization": f"Bearer {credentials.token.get_secret_value()}"
                },
                timeout=30,
                follow_redirects=False,
            ) as client:
                yield (
                    client,
                    git,
                    f"projects/{quote(url.org, safe='')}/repos/{quote(url.repo, safe='')}",
                )

    def _git_remote(self, url: GitUrl, client: httpx.AsyncClient) -> str:
        instance = str(client.base_url).removesuffix("rest/api/1.0/")
        return f"{instance}scm/{quote(url.org, safe='')}/{quote(url.repo, safe='')}.git"

    async def _request(
        self,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
        body: Mapping[str, object] | None = None,
    ) -> httpx.Response:
        target = client.base_url.join(path)
        base = client.base_url
        if (
            target.scheme != "https"
            or target.host != base.host
            or target.port != base.port
            or not target.path.startswith(base.path + "projects/")
            or target.userinfo
            or target.fragment
        ):
            raise BitbucketError("Invalid Data Center API URL")
        try:
            response = await client.request(method, target, params=params, json=body)
        except httpx.HTTPError as e:
            self.logger.warning(
                "Bitbucket Data Center API request failed", error_type=type(e).__name__
            )
            # The exception text can name the host; keep it out of the user message.
            raise BitbucketTransportError(
                "Bitbucket Data Center API request failed: could not reach the"
                " Bitbucket host. Check the URL and network access."
            ) from e
        if not response.is_success:
            raise BitbucketError(
                f"Bitbucket Data Center API request failed (HTTP {response.status_code})",
                status_code=response.status_code,
            )
        return response

    async def _list[T: BaseModel](
        self,
        client: httpx.AsyncClient,
        path: str,
        model: type[T],
        *,
        limit: int,
        params: Mapping[str, str | int] | None = None,
    ) -> list[T]:
        results: list[T] = []
        start: int | None = 0
        while start is not None and len(results) < limit:
            values, start = await self._page_at(
                client,
                path,
                start=start,
                limit=min(_DATA_CENTER_PAGE_MAX, limit - len(results)),
                params=params,
            )
            results.extend(_bitbucket_models(model, values))
        return results[:limit]

    async def _cloud_page(
        self,
        client: httpx.AsyncClient,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
    ) -> NoReturn:
        """Refuse Cloud ``next``-link paging; Data Center pages by offset."""
        raise NotImplementedError(
            "Bitbucket Data Center pages by start offset; use _page_at"
        )

    async def _page_at(
        self,
        client: httpx.AsyncClient,
        path: str,
        *,
        start: int,
        limit: int,
        params: Mapping[str, str | int] | None = None,
    ) -> tuple[list[JsonValue], int | None]:
        """Read one page from ``start``: its raw values and the next start, if any."""
        response = await self._request(
            client,
            "GET",
            path,
            params={**(params or {}), "start": start, "limit": limit},
        )
        try:
            page = DataCenterPage[JsonValue].model_validate_json(response.content)
        except PydanticValidationError as e:
            raise BitbucketError(
                "Bitbucket Data Center returned an invalid page"
            ) from e
        if page.isLastPage:
            return page.values, None
        if page.nextPageStart is None or page.nextPageStart <= start:
            raise BitbucketError("Invalid Data Center pagination")
        return page.values, page.nextPageStart

    async def list_branches(
        self, *, url: GitUrl, limit: int = 100
    ) -> list[GitBranchInfo]:
        if limit <= 0:
            return []
        async with self._connection(url) as (client, _git, path):
            default = await self._model(
                client, f"{path}/default-branch", DataCenterBranch
            )
            branches = await self._list(
                client, f"{path}/branches", DataCenterBranch, limit=limit
            )
            if all(b.name != default.name for b in branches):
                branches = [default, *branches[: limit - 1]]
            return [
                GitBranchInfo(name=b.name, is_default=b.name == default.name)
                for b in branches
            ]

    async def list_commits(
        self, *, url: GitUrl, branch: str = "main", limit: int = 10
    ) -> list[GitCommitInfo]:
        if limit <= 0:
            return []
        async with self._connection(url) as (client, _git, path):
            commits = await self._list(
                client,
                f"{path}/commits",
                DataCenterCommit,
                limit=limit,
                params={"until": f"refs/heads/{branch}"},
            )
            return [
                GitCommitInfo(
                    sha=c.id,
                    message=c.message,
                    author=c.author.name,
                    author_email=c.author.emailAddress,
                    date=_data_center_timestamp(c.authorTimestamp),
                )
                for c in commits
            ]

    async def list_tags(
        self, *, url: GitUrl, limit: int = 100, cursor: str | None = None
    ) -> tuple[list[GitTagInfo], str | None]:
        """Return one page of tags, most recently modified first.

        Data Center's tag API has no tag date, so this uses the tagged commit's
        author date, read with one request per distinct commit. The cursor
        carries Data Center's ``nextPageStart`` offset.
        """
        if limit <= 0:
            return [], None
        page_size = min(limit, TAG_PAGE_MAX)
        start = decode_tag_cursor(cursor, page_size=page_size, first=0)
        async with self._connection(url) as (client, _git, path):
            values, next_start = await self._page_at(
                client,
                f"{path}/tags",
                start=start,
                limit=page_size,
                params={"orderBy": "MODIFICATION"},
            )
            entries = self._tag_entries(DataCenterTag, values)
            dates = await self._data_center_commit_dates(
                client, path, {tag.latestCommit for tag in entries}
            )
        tags = self._build_tags(
            (tag.name, TagCommit(sha=tag.latestCommit, date=dates[tag.latestCommit]))
            for tag in entries
        )
        next_cursor = (
            encode_tag_cursor(next_start, page_size) if next_start is not None else None
        )
        return tags, next_cursor

    async def create_tag(self, *, url: GitUrl, tag: str, sha: str) -> None:
        """Create a lightweight tag through the repository tags API."""
        async with self._connection(url) as (client, _git, path):
            await self._request(
                client, "POST", f"{path}/tags", body={"name": tag, "startPoint": sha}
            )

    async def _data_center_commit_dates(
        self, client: httpx.AsyncClient, path: str, shas: set[str]
    ) -> dict[str, str | None]:
        """Return each commit's author date, or ``None`` if that commit is bad.

        A commit that is missing (404) or malformed leaves its tags undated, so
        they are skipped instead of failing the whole page. Any other failure
        (auth, rate limit, server error, unreachable host) is about the request,
        not the tag, and is raised so the page is not silently incomplete.
        """
        semaphore = asyncio.Semaphore(_DATA_CENTER_TAG_COMMIT_CONCURRENCY)

        async def commit_date(sha: str) -> tuple[str, str | None]:
            try:
                async with semaphore:
                    commit = await self._model(
                        client,
                        f"{path}/commits/{quote(sha, safe='')}",
                        DataCenterCommit,
                    )
            except BitbucketTransportError:
                # An unreachable host is about the request, not this commit.
                raise
            except BitbucketError as e:
                # Validation failures carry no status; 404 means this commit.
                if e.status_code not in (None, 404):
                    raise
                self.logger.warning(
                    "Could not read a tagged commit's date",
                    commit_sha=sha,
                    status_code=e.status_code,
                )
                return sha, None
            return sha, _data_center_timestamp(commit.authorTimestamp)

        tasks = [asyncio.create_task(commit_date(sha)) for sha in shas]
        try:
            return dict(await asyncio.gather(*tasks))
        except BaseException:
            # Stop the sibling reads before the caller closes the client, and
            # collect their outcomes so none is left unretrieved.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def write_files(
        self,
        *,
        url: GitUrl,
        files: dict[str, str],
        message: str,
        branch: str,
        create_pr: bool,
        pr_base_branch: str | None = None,
        branch_start_ref: str | None = None,
        delete_missing_paths_under: Sequence[str] = (),
        expected_commit_sha: str | None = None,
        operation_id: uuid.UUID | None = None,
    ) -> CommitInfo:
        message = self._normalize_commit_message(files, message)
        async with self._connection(url) as (client, git, path):
            default = await self._model(
                client, f"{path}/default-branch", DataCenterBranch
            )
            base = pr_base_branch or url.ref or default.name
            await git.run("check-ref-format", f"refs/heads/{branch}")
            await git.run("check-ref-format", f"refs/heads/{base}")
            if create_pr and branch == base:
                raise TracecatValidationError(
                    "The sync branch must differ from the pull request base branch"
                )
            remote = self._git_remote(url, client)
            exists = await git.branch_exists(remote, branch)
            parent = await git.fetch(
                remote,
                branch if exists else branch_start_ref or base,
                ref_kind="branch",
            )
            if expected_commit_sha is not None and parent != expected_commit_sha:
                raise SyncCommitConflictError(
                    "Target branch changed; create a new preview"
                )
            entries = await git.entries(parent)
            roots = _normalized_roots(delete_missing_paths_under)
            deleted = {
                p for p in entries if p not in files and _path_is_under_roots(p, roots)
            }
            sha = await git.commit(
                parent, files, deleted, sync_commit_message(message, operation_id)
            )
            if sha:
                if expected_commit_sha is not None:
                    try:
                        await git.push_with_lease(
                            remote, sha, branch, parent if exists else None
                        )
                    except GitRefConflictError as exc:
                        raise SyncCommitConflictError(str(exc)) from exc
                else:
                    await git.push(remote, sha, branch)
            info = CommitInfo(
                status=PushStatus.COMMITTED if sha else PushStatus.NO_OP,
                sha=sha,
                ref=branch,
                base_ref=base,
                message=message,
            )
            if create_pr and (sha or exists):
                ahead = await self._list(
                    client,
                    f"{path}/commits",
                    DataCenterCommit,
                    limit=1,
                    params={
                        "until": f"refs/heads/{branch}",
                        "since": f"refs/heads/{base}",
                    },
                )
                if ahead:
                    pr_url, pr_number, reused = await self._upsert_pull_request(
                        client, path, branch, base, message
                    )
                    info = replace(
                        info, pr_url=pr_url, pr_number=pr_number, pr_reused=reused
                    )
            return info

    async def _upsert_pull_request(
        self, client: httpx.AsyncClient, path: str, branch: str, base: str, title: str
    ) -> tuple[str, int, bool]:
        project, repo = path.split("/")[1::2]
        existing = await self._list(
            client,
            f"{path}/pull-requests",
            DataCenterPullRequest,
            limit=10000,
            params={
                "state": "OPEN",
                "direction": "OUTGOING",
                "at": f"refs/heads/{branch}",
            },
        )
        for pr in existing:
            if (
                pr.fromRef.id == f"refs/heads/{branch}"
                and pr.toRef.id == f"refs/heads/{base}"
                and all(
                    ref.repository.slug == unquote(repo)
                    and ref.repository.project.key.casefold()
                    == unquote(project).casefold()
                    for ref in (pr.fromRef, pr.toRef)
                )
            ):
                return self._pr_url(client, path, pr.id), pr.id, True
        repository = {"slug": unquote(repo), "project": {"key": unquote(project)}}
        response = await self._request(
            client,
            "POST",
            f"{path}/pull-requests",
            body={
                "title": title.splitlines()[0],
                "description": await self._sync_request_body(),
                "fromRef": {"id": f"refs/heads/{branch}", "repository": repository},
                "toRef": {"id": f"refs/heads/{base}", "repository": repository},
            },
        )
        pr = DataCenterPullRequest.model_validate_json(response.content)
        return self._pr_url(client, path, pr.id), pr.id, False

    @staticmethod
    def _pr_url(client: httpx.AsyncClient, path: str, number: int) -> str:
        instance = str(client.base_url).removesuffix("rest/api/1.0/")
        return f"{instance}{path}/pull-requests/{number}"
