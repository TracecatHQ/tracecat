"""GitHub App service for workflow store integration."""

from __future__ import annotations

import asyncio
from enum import StrEnum
from typing import Any

from cryptography.fernet import InvalidToken
from github import Auth, Github, GithubIntegration
from github.GithubException import GithubException, UnknownObjectException
from pydantic import SecretStr
from pydantic import ValidationError as PydanticValidationError

from tracecat.authz.controls import require_scope
from tracecat.db.models import OrganizationSecret
from tracecat.exceptions import TracecatException, TracecatNotFoundError
from tracecat.git.types import GitUrl
from tracecat.secrets.enums import SecretType
from tracecat.secrets.schemas import SecretCreate, SecretKeyValue, SecretUpdate
from tracecat.secrets.service import SecretsService
from tracecat.service import BaseOrgService, requires_entitlement
from tracecat.tiers.enums import Entitlement
from tracecat.vcs.exceptions import VcsProviderError
from tracecat.vcs.github.schemas import (
    GitHubAppConfig,
    GitHubAppCredentials,
    GitHubAppRepository,
)


class GitHubAppError(VcsProviderError):
    """GitHub App operation error."""


class GitHubAppSecretState(StrEnum):
    """State of the stored GitHub App org secret."""

    MISSING = "missing"
    VALID = "valid"
    CORRUPTED = "corrupted"


class GitHubAppService(BaseOrgService):
    """GitHub App service for workflow store integration (organization-level)."""

    service_name = "github_app"

    # ============================================================================
    # Organization-level methods
    # ============================================================================

    @requires_entitlement(Entitlement.GIT_SYNC)
    @require_scope("org:vcs:update")
    async def register_app(
        self,
        app_id: str,
        private_key_pem: SecretStr,
        webhook_secret: SecretStr | None = None,
        client_id: str | None = None,
    ) -> GitHubAppConfig:
        """Register GitHub App credentials for the organization.

        Args:
            app_id: GitHub App ID
            private_key_pem: GitHub App private key in PEM format
            webhook_secret: Optional webhook secret
            client_id: Optional client ID

        Returns:
            GitHub App configuration
        """
        # Validate credentials using the Pydantic model
        credentials = GitHubAppCredentials(
            app_id=app_id,
            private_key=private_key_pem,
            webhook_secret=webhook_secret,
            client_id=client_id,
        )

        # Prepare secret keys for storage
        secret_keys = [
            SecretKeyValue(key="app_id", value=SecretStr(credentials.app_id)),
            SecretKeyValue(key="private_key", value=credentials.private_key),
        ]

        if credentials.webhook_secret:
            secret_keys.append(
                SecretKeyValue(key="webhook_secret", value=credentials.webhook_secret)
            )

        if credentials.client_id:
            secret_keys.append(
                SecretKeyValue(key="client_id", value=SecretStr(credentials.client_id))
            )

        # Store credentials as organization secret
        secrets_service = SecretsService(session=self.session, role=self.role)
        secret_create = SecretCreate(
            name="github-app-credentials",
            type=SecretType.GITHUB_APP,
            description="GitHub App credentials for workflow synchronization",
            keys=secret_keys,
            tags={"purpose": "github-app", "provider": "github"},
        )

        await secrets_service._create_org_secret(secret_create)

        # Create config with basic info (no installation_id yet)
        config = GitHubAppConfig(
            installation_id=0,  # Will be set later during installation callback
            app_id=app_id,
            client_id=client_id,
        )

        self.logger.info(
            "Registered GitHub App credentials as organization secret",
            app_id=app_id,
            has_webhook_secret=webhook_secret is not None,
            has_client_id=client_id is not None,
        )

        return config

    @requires_entitlement(Entitlement.GIT_SYNC)
    @require_scope("org:vcs:update")
    async def register_existing_app(
        self,
        app_id: str,
        private_key_pem: SecretStr,
        webhook_secret: SecretStr | None = None,
        client_id: str | None = None,
    ) -> GitHubAppConfig:
        """Register existing GitHub App credentials that were created outside of Tracecat.

        Use this method when you have an existing GitHub App that was created manually
        in GitHub's settings, and you want to store its credentials in Tracecat.

        Args:
            app_id: GitHub App ID
            private_key_pem: GitHub App private key in PEM format
            webhook_secret: Optional webhook secret
            client_id: Optional client ID

        Returns:
            GitHub App configuration

        Raises:
            GitHubAppError: If credentials already exist or are invalid
        """
        secret_state, _secret, _credentials = await self._get_github_app_secret_state()
        if secret_state is not GitHubAppSecretState.MISSING:
            raise GitHubAppError(
                "GitHub App credentials already exist. Use update_github_app_credentials() to modify them."
            )

        # Delegate to the main register_app method
        return await self.register_app(
            app_id, private_key_pem, webhook_secret, client_id
        )

    def _build_secret_update(
        self,
        *,
        app_id: str,
        private_key_pem: SecretStr,
        webhook_secret: SecretStr | None,
        client_id: str | None,
    ) -> SecretUpdate:
        """Build a full replacement key payload for the GitHub App secret."""
        secret_keys = [
            SecretKeyValue(key="app_id", value=SecretStr(app_id)),
            SecretKeyValue(key="private_key", value=private_key_pem),
        ]

        if webhook_secret:
            secret_keys.append(
                SecretKeyValue(key="webhook_secret", value=webhook_secret)
            )

        if client_id:
            secret_keys.append(
                SecretKeyValue(key="client_id", value=SecretStr(client_id))
            )

        return SecretUpdate(keys=secret_keys)

    async def _get_github_app_secret_state(
        self,
    ) -> tuple[
        GitHubAppSecretState,
        OrganizationSecret | None,
        GitHubAppCredentials | None,
    ]:
        """Classify the stored GitHub App secret without failing on corruption."""
        secrets_service = SecretsService(session=self.session, role=self.role)
        try:
            secret = await secrets_service._get_github_app_org_secret()
        except TracecatNotFoundError:
            return GitHubAppSecretState.MISSING, None, None

        if secret.type != SecretType.GITHUB_APP:
            raise GitHubAppError(
                "Stored secret 'github-app-credentials' is not a GitHub App secret."
            )

        try:
            decrypted_keys = secrets_service.decrypt_keys(secret.encrypted_keys)
            key_dict = {kv.key: kv.value.get_secret_value() for kv in decrypted_keys}
            credentials = GitHubAppCredentials.model_validate(key_dict)
        except (InvalidToken, PydanticValidationError, ValueError) as e:
            self.logger.warning(
                "Stored GitHub App credentials are corrupted; allowing reconfiguration",
                secret_id=str(secret.id),
                error_type=type(e).__name__,
            )
            return GitHubAppSecretState.CORRUPTED, secret, None

        return GitHubAppSecretState.VALID, secret, credentials

    @requires_entitlement(Entitlement.GIT_SYNC)
    @require_scope("org:vcs:update")
    async def update_github_app_credentials(
        self,
        app_id: str | None = None,
        private_key_pem: SecretStr | None = None,
        webhook_secret: SecretStr | None = None,
        client_id: str | None = None,
    ) -> GitHubAppConfig:
        """Update existing GitHub App credentials.

        Args:
            app_id: New GitHub App ID (optional)
            private_key_pem: New GitHub App private key in PEM format (optional)
            webhook_secret: New webhook secret (optional)
            client_id: New client ID (optional)

        Returns:
            Updated GitHub App configuration

        Raises:
            GitHubAppError: If no credentials exist or update fails
        """
        (
            secret_state,
            secret,
            existing_credentials,
        ) = await self._get_github_app_secret_state()
        if secret_state is GitHubAppSecretState.MISSING or secret is None:
            raise GitHubAppError(
                "No existing GitHub App credentials found. Use register_existing_app() first."
            )
        if existing_credentials is None:
            raise GitHubAppError(
                "Stored GitHub App credentials are corrupted. Re-enter all values to recover them."
            )

        # Use existing values if new ones aren't provided
        updated_credentials = GitHubAppCredentials(
            app_id=app_id if app_id is not None else existing_credentials.app_id,
            private_key=private_key_pem
            if private_key_pem is not None
            else existing_credentials.private_key,
            webhook_secret=webhook_secret
            if webhook_secret is not None
            else existing_credentials.webhook_secret,
            client_id=client_id
            if client_id is not None
            else existing_credentials.client_id,
        )

        # Update the organization secret
        secrets_service = SecretsService(session=self.session, role=self.role)
        secret_update = self._build_secret_update(
            app_id=updated_credentials.app_id,
            private_key_pem=updated_credentials.private_key,
            webhook_secret=updated_credentials.webhook_secret,
            client_id=updated_credentials.client_id,
        )
        await secrets_service._update_org_secret(secret=secret, params=secret_update)

        # Create config with basic info
        config = GitHubAppConfig(
            installation_id=0,  # Will be set later during installation callback
            app_id=updated_credentials.app_id,
            client_id=updated_credentials.client_id,
        )

        self.logger.info(
            "Updated GitHub App credentials",
            app_id=updated_credentials.app_id,
            has_webhook_secret=updated_credentials.webhook_secret is not None,
            has_client_id=updated_credentials.client_id is not None,
        )

        return config

    @requires_entitlement(Entitlement.GIT_SYNC)
    @require_scope("org:vcs:update")
    async def save_github_app_credentials(
        self,
        app_id: str,
        private_key_pem: SecretStr,
        webhook_secret: SecretStr | None = None,
        client_id: str | None = None,
    ) -> tuple[GitHubAppConfig, bool]:
        """Save GitHub App credentials (create if new, update if exists).

        Args:
            app_id: GitHub App ID
            private_key_pem: GitHub App private key in PEM format
            webhook_secret: Optional webhook secret
            client_id: Optional client ID

        Returns:
            Tuple of (GitHubAppConfig, was_created: bool)
            was_created is True if credentials were newly created, False if updated

        Raises:
            GitHubAppError: If operation fails
        """
        (
            secret_state,
            secret,
            existing_credentials,
        ) = await self._get_github_app_secret_state()
        match secret_state:
            case GitHubAppSecretState.MISSING:
                config = await self.register_app(
                    app_id=app_id,
                    private_key_pem=private_key_pem,
                    webhook_secret=webhook_secret,
                    client_id=client_id,
                )

                self.logger.info(
                    "Created new GitHub App credentials",
                    app_id=app_id,
                )

                return config, True
            case GitHubAppSecretState.CORRUPTED:
                if secret is None:
                    raise GitHubAppError(
                        "Stored GitHub App credentials could not be recovered."
                    )
                secrets_service = SecretsService(session=self.session, role=self.role)
                secret_update = self._build_secret_update(
                    app_id=app_id,
                    private_key_pem=private_key_pem,
                    webhook_secret=webhook_secret,
                    client_id=client_id,
                )
                await secrets_service._update_org_secret(
                    secret=secret, params=secret_update
                )
                config = GitHubAppConfig(
                    installation_id=0,
                    app_id=app_id,
                    client_id=client_id,
                )
                self.logger.info(
                    "Recovered corrupted GitHub App credentials",
                    app_id=app_id,
                    secret_id=str(secret.id),
                )
                return config, False
            case GitHubAppSecretState.VALID:
                config = await self.update_github_app_credentials(
                    app_id=app_id,
                    private_key_pem=private_key_pem,
                    webhook_secret=webhook_secret,
                    client_id=client_id,
                )

                self.logger.info(
                    "Updated existing GitHub App credentials",
                    app_id=app_id,
                    previous_app_id=existing_credentials.app_id
                    if existing_credentials
                    else None,
                )

                return config, False

        raise GitHubAppError("Failed to save GitHub App credentials")

    @requires_entitlement(Entitlement.GIT_SYNC)
    @require_scope("org:vcs:delete")
    async def delete_github_app_credentials(self) -> None:
        """Delete GitHub App credentials for the organization.

        Raises:
            GitHubAppError: If no credentials exist or deletion fails
        """
        try:
            secrets_service = SecretsService(session=self.session, role=self.role)
            secret = await secrets_service._get_github_app_org_secret()
            if secret.type != SecretType.GITHUB_APP:
                raise GitHubAppError(
                    "Stored secret 'github-app-credentials' is not a GitHub App secret."
                )
            await secrets_service._delete_org_secret(secret)
            self.logger.info("Deleted GitHub App credentials")
        except TracecatNotFoundError as e:
            self.logger.error("Failed to delete GitHub App credentials", error=str(e))
            raise GitHubAppError(
                "Failed to delete GitHub App credentials: credentials not found"
            ) from e
        except TracecatException as e:
            self.logger.error("Failed to delete GitHub App credentials", error=str(e))
            raise GitHubAppError("Failed to delete GitHub App credentials") from e

    @requires_entitlement(Entitlement.GIT_SYNC)
    @require_scope("org:vcs:read")
    async def get_github_app_credentials_status(self) -> dict[str, Any]:
        """Get the status of GitHub App credentials.

        Returns:
            Dictionary with credentials status information
        """
        secret_state, secret, credentials = await self._get_github_app_secret_state()
        match secret_state:
            case GitHubAppSecretState.VALID if secret and credentials:
                has_webhook_secret = credentials.webhook_secret is not None
                webhook_secret_preview = None
                if credentials.webhook_secret is not None:
                    raw = credentials.webhook_secret.get_secret_value()
                    webhook_secret_preview = (
                        raw[:4] + "****" if len(raw) >= 4 else "****"
                    )

                return {
                    "exists": True,
                    "is_corrupted": False,
                    "app_id": credentials.app_id,
                    "has_webhook_secret": has_webhook_secret,
                    "webhook_secret_preview": webhook_secret_preview,
                    "client_id": credentials.client_id,
                    "created_at": secret.created_at.isoformat()
                    if secret.created_at
                    else None,
                }
            case GitHubAppSecretState.CORRUPTED if secret:
                return {
                    "exists": True,
                    "is_corrupted": True,
                    "app_id": None,
                    "has_webhook_secret": False,
                    "webhook_secret_preview": None,
                    "client_id": None,
                    "created_at": secret.created_at.isoformat()
                    if secret.created_at
                    else None,
                }
            case _:
                return {
                    "exists": False,
                    "is_corrupted": False,
                    "app_id": None,
                    "has_webhook_secret": False,
                    "webhook_secret_preview": None,
                    "client_id": None,
                    "created_at": None,
                }

    @requires_entitlement(Entitlement.GIT_SYNC)
    @require_scope("org:vcs:read")
    async def get_github_app_credentials(self) -> GitHubAppCredentials:
        """Retrieve GitHub App credentials from organization secret.

        Returns:
            GitHub App credentials

        Raises:
            GitHubAppError: If credentials are not found or invalid
        """
        secret_state, _secret, credentials = await self._get_github_app_secret_state()
        match secret_state:
            case GitHubAppSecretState.MISSING:
                raise GitHubAppError(
                    "Failed to retrieve GitHub App credentials: credentials not found"
                )
            case GitHubAppSecretState.CORRUPTED:
                raise GitHubAppError(
                    "Failed to retrieve GitHub App credentials: invalid credential data"
                )
            case GitHubAppSecretState.VALID if credentials:
                self.logger.debug(
                    "Retrieved GitHub App credentials from organization secret"
                )
                return credentials

        raise GitHubAppError("Failed to retrieve GitHub App credentials")

    @requires_entitlement(Entitlement.GIT_SYNC)
    @require_scope("workspace_sync:push", "workspace_sync:pull", require_all=False)
    async def get_github_client_for_repo(
        self, repo_url: GitUrl, *, release_read_session: bool = False
    ) -> Github:
        """Get authenticated PyGithub client for a specific repository.

        Args:
            repo_url: Git repository URL

        Returns:
            Authenticated PyGithub client for the repository

        Raises:
            GitHubAppError: If authentication fails or app not installed
        """
        secret_state, _secret, credentials = await self._get_github_app_secret_state()
        match secret_state:
            case GitHubAppSecretState.MISSING:
                raise GitHubAppError(
                    "Failed to retrieve GitHub App credentials: credentials not found"
                )
            case GitHubAppSecretState.CORRUPTED:
                raise GitHubAppError(
                    "Failed to retrieve GitHub App credentials: invalid credential data"
                )

        if credentials is None:
            raise GitHubAppError("Failed to retrieve GitHub App credentials")

        # The durable preview fetch uses a dedicated read-only session. Release
        # its credential lookup transaction before calling the remote provider.
        if release_read_session:
            await self.session.commit()

        # Normalize private key format to handle common formatting issues
        raw_private_key = credentials.private_key.get_secret_value()
        normalized_private_key = self._normalize_private_key(raw_private_key)

        # Create GithubIntegration
        auth = Auth.AppAuth(
            app_id=int(credentials.app_id),
            private_key=normalized_private_key,
        )
        gh_integration = GithubIntegration(auth=auth)

        try:
            # Get installation for the repository
            installation = await asyncio.to_thread(
                gh_integration.get_repo_installation,
                owner=repo_url.org,
                repo=repo_url.repo,
            )

            self.logger.debug(
                "Retrieved installation for repository",
                installation_id=installation.id,
                repo=f"{repo_url.org}/{repo_url.repo}",
            )

            # Get authenticated GitHub client for this installation
            # This handles token generation automatically
            return installation.get_github_for_installation()

        except UnknownObjectException as e:
            if e.status == 404:
                raise GitHubAppError(
                    f"App is not installed on {repo_url.org}/{repo_url.repo}"
                ) from e
            raise GitHubAppError(f"Error getting GitHub client: {e}") from e
        except GithubException as e:
            self.logger.error(
                "GitHub API error getting client for repository",
                status=e.status,
                data=e.data,
                repo=f"{repo_url.org}/{repo_url.repo}",
            )
            raise GitHubAppError(f"GitHub API error: {e.status} - {e.data}") from e
        finally:
            gh_integration.close()

    @requires_entitlement(Entitlement.GIT_SYNC)
    @require_scope("workspace_sync:read", "workspace_sync:update", require_all=False)
    async def list_accessible_repositories(self) -> list[GitHubAppRepository]:
        """List repositories granted to the configured GitHub App installation.

        Returns:
            Repositories accessible through the configured GitHub App credentials.

        Raises:
            GitHubAppError: If credentials are missing, corrupted, or the GitHub API fails.
        """
        secret_state, _secret, credentials = await self._get_github_app_secret_state()
        match secret_state:
            case GitHubAppSecretState.MISSING:
                raise GitHubAppError(
                    "Failed to retrieve GitHub App credentials: credentials not found"
                )
            case GitHubAppSecretState.CORRUPTED:
                raise GitHubAppError(
                    "Failed to retrieve GitHub App credentials: invalid credential data"
                )

        if credentials is None:
            raise GitHubAppError("Failed to retrieve GitHub App credentials")

        raw_private_key = credentials.private_key.get_secret_value()
        normalized_private_key = self._normalize_private_key(raw_private_key)

        try:
            app_id = int(credentials.app_id)
        except ValueError as e:
            raise GitHubAppError(
                "Failed to retrieve GitHub App credentials: invalid credential data"
            ) from e

        auth = Auth.AppAuth(
            app_id=app_id,
            private_key=normalized_private_key,
        )
        gh_integration = GithubIntegration(auth=auth)

        def collect_repositories() -> list[GitHubAppRepository]:
            repositories_by_id: dict[int, GitHubAppRepository] = {}
            for installation in gh_integration.get_installations():
                account = installation.account
                account_login = getattr(account, "login", "unknown")
                account_type = getattr(account, "type", None)

                for repo in installation.get_repos():
                    repositories_by_id[repo.id] = GitHubAppRepository(
                        id=repo.id,
                        name=repo.name,
                        full_name=repo.full_name,
                        private=repo.private,
                        default_branch=repo.default_branch or "main",
                        git_url=f"git+ssh://git@github.com/{repo.full_name}.git",
                        html_url=repo.html_url,
                        installation_id=installation.id,
                        installation_account=account_login,
                        installation_account_type=account_type,
                    )

            return sorted(
                repositories_by_id.values(),
                key=lambda repository: repository.full_name.lower(),
            )

        try:
            return await asyncio.to_thread(collect_repositories)
        except GithubException as e:
            self.logger.error(
                "GitHub API error listing accessible repositories",
                status=e.status,
                data=e.data,
            )
            raise GitHubAppError(f"GitHub API error: {e.status}") from e
        finally:
            gh_integration.close()

    def _normalize_private_key(self, private_key: str) -> str:
        """Normalize private key format to handle common formatting issues.

        Args:
            private_key: Raw private key string from secret storage

        Returns:
            Normalized private key string
        """
        # Remove any leading/trailing whitespace
        normalized = private_key.strip()

        # Convert Windows line endings to Unix
        normalized = normalized.replace("\r\n", "\n")

        # Remove any extra whitespace from individual lines while preserving structure
        lines = normalized.split("\n")
        cleaned_lines = []

        for line in lines:
            # Only strip whitespace, don't remove empty lines as they may be significant
            cleaned_lines.append(line.rstrip())

        # Rejoin with Unix line endings
        normalized = "\n".join(cleaned_lines)

        # Ensure the key ends with a newline (some parsers expect this)
        if not normalized.endswith("\n"):
            normalized += "\n"

        self.logger.debug(
            "Normalized private key format",
            original_length=len(private_key),
            normalized_length=len(normalized),
            has_crlf="\r\n" in private_key,
        )

        return normalized
