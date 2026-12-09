"""AWS credentials of calu as root while it works as another user (`calu.asuser`, D206).

After `asuser.enter` every thread of calu opens files as the user Claude Code runs as. The
checkers' Bedrock client is botocore, which reads root's AWS files lazily: the config, the
shared credentials and the SSO token cache below `~/.aws`, at its first call and again at each
refresh. Opened as the user, root's token file fails, and botocore's file cache turns the
failure into `KeyError(<sha1 of the SSO session>)`, which reached the person as "The command
checker failed (KeyError: '7505...')".

    checker thread (user's file access)
        └─ botocore client ── credentials? ──► RootCredentialProvider.load / refresh
                                                  └─ asuser.as_root: a fresh botocore
                                                     session resolves them as root

The session itself is built as root as well (`root_session`): botocore reads the config when
it builds its credential resolver, and with `AWS_PROFILE` set a config the user cannot open is
"The config profile (default) could not be found".

Root's AWS files then decide what runs as root: a `credential_process` in the config is a
program botocore starts with calu's real uid. `unsafe_aws_files` reports the files another
user could change, and calu refuses to work as another user while there is one.
"""

import datetime
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from calu import asuser

REFRESH_WITHOUT_EXPIRY = datetime.timedelta(minutes=10)
"""When refreshable credentials name no expiry, how long they are used before calu resolves
them again."""


def aws_paths(environ: Mapping[str, str], home: Path) -> list[Path]:
    """Name the AWS files and directories that decide root's AWS credentials, if they exist.

    Args:
        environ: calu's environment (`AWS_CONFIG_FILE` and `AWS_SHARED_CREDENTIALS_FILE`
            replace the default files, as for botocore).
        home: The home directory botocore expands `~` to: `$HOME` of calu's process.

    Returns:
        Of `~/.aws`, the config file, the shared credentials file, `~/.aws/sso/cache` and
        `~/.aws/cli/cache`: those that exist, in that order.
    """
    base = home / ".aws"
    candidates = [
        base,
        Path(environ.get("AWS_CONFIG_FILE") or base / "config"),
        Path(environ.get("AWS_SHARED_CREDENTIALS_FILE") or base / "credentials"),
        base / "sso" / "cache",
        base / "cli" / "cache",
    ]
    return [path for path in candidates if path.exists()]


def unsafe_aws_files(environ: Mapping[str, str], home: Path) -> list[str]:
    """Find what somebody other than root could change among root's AWS files.

    Reads only file metadata (`asuser.writable_by_others` over `aws_paths` and their parents).

    Args:
        environ: calu's environment.
        home: The home directory botocore expands `~` to: `$HOME` of calu's process.

    Returns:
        One sentence per file or directory that is not root's or is writable by its group or
        by everybody; empty when there is none or no AWS file exists.
    """
    return asuser.writable_by_others(aws_paths(environ, home))


def unsafe_aws_message(problems: list[str]) -> str:
    """Return the refusal for root's AWS files that another user can change.

    Args:
        problems: What `unsafe_aws_files` found; not empty.

    Returns:
        The message: what is wrong, why it matters, and the commands that fix it.
    """
    return (
        "root's AWS files can be changed by another user: "
        + "; ".join(problems[:3])
        + ". calu as root reads them for the checkers' Bedrock credentials, and a "
        "credential_process named there runs as root. Give them to root alone: "
        "chown -R root:root ~root/.aws && chmod -R go-rwx ~root/.aws"
    )


def _resolve_as_root() -> Any:
    """Resolve AWS credentials with a fresh botocore session, with root's file access.

    Returns:
        `(frozen credentials, expiry or None, refreshable)`: the credentials' current values,
        the expiry botocore keeps for refreshable ones, and whether they are refreshable; or
        None when botocore finds none.
    """
    from botocore.credentials import RefreshableCredentials
    from botocore.session import get_session

    def resolve() -> Any:
        """Ask botocore's default chain; runs in the thread `as_root` gives it.

        Returns:
            The tuple or None, as `_resolve_as_root` describes.
        """
        found = get_session().get_credentials()
        if found is None:
            return None
        frozen = found.get_frozen_credentials()
        if isinstance(found, RefreshableCredentials):
            # botocore names the expiry only in a private attribute; without it calu
            # resolves again after REFRESH_WITHOUT_EXPIRY.
            return frozen, getattr(found, "_expiry_time", None), True
        return frozen, None, False

    return asuser.as_root(resolve)


def _metadata() -> dict[str, str]:
    """Return credentials resolved as root in the form botocore's refresh expects.

    Returns:
        `access_key`, `secret_key`, `token` and `expiry_time` (ISO 8601, UTC).

    Raises:
        botocore.exceptions.NoCredentialsError: If botocore finds no credentials any more.
    """
    from botocore.exceptions import NoCredentialsError

    found = _resolve_as_root()
    if found is None:
        raise NoCredentialsError()
    frozen, expiry, _ = found
    now = datetime.datetime.now(datetime.UTC)
    if expiry is None:
        expiry = now + REFRESH_WITHOUT_EXPIRY
    return {
        "access_key": frozen.access_key,
        "secret_key": frozen.secret_key,
        "token": frozen.token or "",
        "expiry_time": expiry.astimezone(datetime.UTC).isoformat(),
    }


def _provider() -> Any:
    """Build the credential provider that resolves root's credentials as root.

    Returns:
        A botocore `CredentialProvider` whose `load` returns static credentials as they are
        and wraps refreshable ones (SSO, assumed roles, `credential_process`) so that each
        refresh resolves them again as root; None from `load` when there are none.
    """
    from botocore.credentials import CredentialProvider, Credentials, RefreshableCredentials

    class RootCredentialProvider(CredentialProvider):
        """Root's AWS credentials, resolved with root's file access (see the module)."""

        METHOD = "calu-as-root"
        CANONICAL_NAME = "calu-as-root"

        def load(self) -> Any:
            """Resolve the credentials as root.

            Returns:
                Credentials, refreshable credentials or None (see `_provider`).
            """
            found = _resolve_as_root()
            if found is None:
                return None
            frozen, _, refreshable = found
            if not refreshable:
                return Credentials(frozen.access_key, frozen.secret_key, frozen.token, self.METHOD)
            return RefreshableCredentials.create_from_metadata(
                _metadata(), refresh_using=_metadata, method=self.METHOD
            )

    return RootCredentialProvider()


def root_session() -> Any:
    """Return a botocore session for calu's own AWS calls (the checkers' Bedrock client).

    Before `asuser.enter`, or without it, this is botocore's ordinary session. After it, the
    session's credentials are resolved and refreshed with root's file access (see the
    module). The session is built with root's file access too: building the credential
    resolver reads the AWS config (`metadata_service_timeout`, the profile), and with
    `AWS_PROFILE` set a config the user cannot open is "profile not found". botocore keeps
    the config it read, so later lookups in other threads do not open the file again.
    Create clients with `client_as_root`, which reads the rest of the config as root.

    Returns:
        A `botocore.session.Session`.
    """
    from botocore.session import get_session

    def build() -> Any:
        """Create the session and put the root provider first; runs as root after `enter`.

        Returns:
            The session.
        """
        session = get_session()
        if asuser.active() is not None:
            resolver = session.get_component("credential_provider")
            resolver.insert_before("env", _provider())
            session.get_scoped_config()  # read now, as root, and kept by the session
        return session

    return asuser.as_root(build)


def client_as_root(service: str, region: str | None = None) -> Any:
    """Create a boto3 client on `root_session`, reading root's AWS config as root.

    Args:
        service: The AWS service, for example "bedrock-runtime".
        region: The region; None takes it from the environment or root's AWS config.

    Returns:
        A boto3 client. botocore resolves its credentials while creating it, here as root,
        and each refresh goes through `root_session`'s provider, also as root.
    """
    import boto3

    session = boto3.Session(botocore_session=root_session())
    return asuser.as_root(lambda: session.client(service, region_name=region))
