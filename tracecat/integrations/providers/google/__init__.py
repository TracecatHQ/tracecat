"""Google OAuth providers."""

from .admin import GoogleAdminACProvider, GoogleAdminCCProvider
from .chronicle import GoogleChronicleACProvider, GoogleChronicleCCProvider
from .cloud_logging import GoogleCloudLoggingACProvider, GoogleCloudLoggingCCProvider
from .common import (
    GoogleAuthorizationCodeOAuthProvider,
    get_google_ac_metadata,
    get_google_cc_metadata,
)
from .docs import GoogleDocsACProvider, GoogleDocsCCProvider
from .drive import GoogleDriveACProvider, GoogleDriveCCProvider
from .forms import GoogleFormsACProvider, GoogleFormsCCProvider
from .gmail import GoogleGmailACProvider, GoogleGmailCCProvider
from .service_account import GoogleServiceAccountOAuthProvider
from .sheets import GoogleSheetsACProvider, GoogleSheetsCCProvider
from .slides import GoogleSlidesACProvider, GoogleSlidesCCProvider
from .vault import GoogleVaultACProvider, GoogleVaultCCProvider

__all__ = [
    "GoogleAdminACProvider",
    "GoogleAdminCCProvider",
    "GoogleAuthorizationCodeOAuthProvider",
    "GoogleChronicleACProvider",
    "GoogleChronicleCCProvider",
    "GoogleCloudLoggingACProvider",
    "GoogleCloudLoggingCCProvider",
    "GoogleDocsACProvider",
    "GoogleDocsCCProvider",
    "GoogleDriveACProvider",
    "GoogleDriveCCProvider",
    "GoogleFormsACProvider",
    "GoogleFormsCCProvider",
    "GoogleGmailACProvider",
    "GoogleGmailCCProvider",
    "GoogleServiceAccountOAuthProvider",
    "GoogleSheetsACProvider",
    "GoogleSheetsCCProvider",
    "GoogleSlidesACProvider",
    "GoogleSlidesCCProvider",
    "GoogleVaultACProvider",
    "GoogleVaultCCProvider",
    "get_google_ac_metadata",
    "get_google_cc_metadata",
]
