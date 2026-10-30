"""Sign in to the Gmail test account and store the OAuth token locally."""

import os
import sys

from google_auth_oauthlib.flow import InstalledAppFlow

from leadops.config import Settings
from leadops.integrations.gmail_adapter import SCOPES, save_token


def main() -> int:
    settings = Settings()
    if not settings.gmail_credentials_path.is_file():
        print(f"OAuth client file not found: {settings.gmail_credentials_path}")
        print("Download the Desktop OAuth client JSON from Google Cloud Console and save it there.")
        return 1

    flow = InstalledAppFlow.from_client_secrets_file(str(settings.gmail_credentials_path), SCOPES)
    # prompt=consent makes Google issue a new refresh token when signing in again.
    credentials = flow.run_local_server(port=0, prompt="consent")
    save_token(credentials, settings.gmail_token_path)

    print(f"Token saved to {settings.gmail_token_path}")
    if os.name != "posix":
        print("Note: on Windows, access to the token file is restricted by the user profile.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
