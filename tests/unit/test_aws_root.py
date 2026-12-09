"""calu.aws_root: root's AWS credentials resolved as root, and the check of root's AWS files.

The tests make no AWS call and read no real AWS file: every AWS variable points at files in
the test's temporary directory, and the credentials are made-up values. One test runs a
`credential_process` from such a config: `python -c` printing made-up credentials. Nothing
is printed when a test passes.
"""

import datetime
import json
import os
import shlex
import sys
from pathlib import Path

import pytest

from calu import asuser, aws_root
from calu.launch import RunAs

AWS_VARIABLES = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_PROFILE",
    "AWS_DEFAULT_PROFILE",
    "AWS_CONFIG_FILE",
    "AWS_SHARED_CREDENTIALS_FILE",
    "AWS_REGION",
    "AWS_DEFAULT_REGION",
)


@pytest.fixture
def isolated_aws(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point botocore at empty files in `tmp_path`, so no real AWS file or variable is read.

    Returns:
        The temporary directory; `config` there is the AWS config file.
    """
    for name in AWS_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    return tmp_path


@pytest.fixture
def working_as_user(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Pretend calu works as another user, and record each `as_root` call.

    `as_root` calls the function directly: switching the file-system uid needs root.

    Returns:
        A list that gets one entry per `as_root` call.
    """
    calls: list[str] = []

    def recorded(work, *arguments):
        calls.append(getattr(work, "__name__", "work"))
        return work(*arguments)

    monkeypatch.setattr(asuser, "_active", RunAs(uid=1000, gid=1000, home="/home/ada"))
    monkeypatch.setattr(asuser, "as_root", recorded)
    return calls


def test_aws_paths_names_existing_files_and_follows_the_variables(tmp_path: Path) -> None:
    """Only existing files are named, and AWS_CONFIG_FILE replaces ~/.aws/config."""
    home = tmp_path / "home"
    (home / ".aws" / "sso" / "cache").mkdir(parents=True)
    (home / ".aws" / "config").write_text("")
    elsewhere = tmp_path / "other-config"
    elsewhere.write_text("")
    assert aws_root.aws_paths({}, home) == [
        home / ".aws",
        home / ".aws" / "config",
        home / ".aws" / "sso" / "cache",
    ]
    assert elsewhere in aws_root.aws_paths({"AWS_CONFIG_FILE": str(elsewhere)}, home)
    assert aws_root.aws_paths({}, tmp_path / "nobody") == []


def test_unsafe_aws_files_reports_files_that_are_not_roots(tmp_path: Path) -> None:
    """Files owned by the test's own uid are reported (unless the test runs as root)."""
    home = tmp_path / "home"
    (home / ".aws").mkdir(parents=True)
    (home / ".aws" / "config").write_text("")
    problems = aws_root.unsafe_aws_files({}, home)
    if os.geteuid() == 0:
        pytest.skip("as root the temporary files are root's")
    assert any(str(home / ".aws") in problem for problem in problems)
    assert "chown -R root:root" in aws_root.unsafe_aws_message(problems)


def test_unsafe_aws_files_is_empty_without_aws_files(tmp_path: Path) -> None:
    """No AWS file means nothing to refuse."""
    assert aws_root.unsafe_aws_files({}, tmp_path) == []


def test_root_session_is_botocores_own_before_enter(
    isolated_aws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without `asuser.enter` the credentials come from botocore's chain as usual."""
    monkeypatch.setattr(asuser, "_active", None)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "made-up")
    credentials = aws_root.root_session().get_credentials()
    assert credentials.method == "env"


def test_static_credentials_are_resolved_as_root(
    isolated_aws: Path, monkeypatch: pytest.MonkeyPatch, working_as_user: list[str]
) -> None:
    """After `enter`, the first lookup goes through `as_root`, whatever the source."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "made-up")
    credentials = aws_root.root_session().get_credentials()
    assert credentials.method == "calu-as-root"
    assert credentials.access_key == "AKIDEXAMPLE"
    assert working_as_user


def test_each_refresh_is_resolved_as_root(isolated_aws: Path, working_as_user: list[str]) -> None:
    """Credentials about to expire are refreshed at each access, and every refresh is root's.

    This is the case of the person's KeyError: botocore read the SSO token file at a refresh,
    in a thread with the user's file access.
    """
    expiration = datetime.datetime.now(datetime.UTC) + datetime.timedelta(minutes=2)
    printed = json.dumps(
        {
            "Version": 1,
            "AccessKeyId": "AKIDREFRESHED",
            "SecretAccessKey": "made-up",
            "SessionToken": "made-up-token",
            "Expiration": expiration.isoformat(),
        }
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(f'print({printed!r})')}"
    (isolated_aws / "config").write_text(f"[default]\ncredential_process = {command}\n")
    credentials = aws_root.root_session().get_credentials()
    assert credentials.method == "calu-as-root"
    before = len(working_as_user)
    assert credentials.access_key == "AKIDREFRESHED"  # within botocore's window: refreshes
    assert len(working_as_user) > before


def test_bedrock_model_gets_a_client_made_as_root(
    isolated_aws: Path, monkeypatch: pytest.MonkeyPatch, working_as_user: list[str]
) -> None:
    """After `enter`, `resolve_model` builds the Bedrock client through `client_as_root`."""
    from calu.models import BEDROCK_EU_REGION, resolve_model

    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "made-up")
    model = resolve_model("bedrock:eu.anthropic.claude-haiku-4-5-20251001-v1:0")
    client = model._provider.client  # type: ignore[union-attr]
    assert client.meta.region_name == BEDROCK_EU_REGION
    assert "<lambda>" in working_as_user  # the client itself was created as root
    assert client._request_signer._credentials.method == "calu-as-root"


def test_session_and_client_read_a_named_profile_as_root(
    isolated_aws: Path, monkeypatch: pytest.MonkeyPatch, working_as_user: list[str]
) -> None:
    """With `AWS_PROFILE` set, a config only root can open still gives a session and a client.

    This is the person's "profile not found": building the credential resolver reads the
    config, and the user's file access could not open root's. The config is moved into place
    only while an `as_root` call runs (calls nest) and moved away again after it.
    """
    config = isolated_aws / "config"
    hidden = isolated_aws / "config.root-only"
    hidden.write_text(
        "[default]\naws_access_key_id = AKIDEXAMPLE\naws_secret_access_key = made-up\n"
        "region = eu-west-1\n"
    )
    monkeypatch.setenv("AWS_PROFILE", "default")

    depth = [0]

    def only_as_root(work, *arguments):
        working_as_user.append(getattr(work, "__name__", "work"))
        if depth[0] == 0:
            hidden.rename(config)
        depth[0] += 1
        try:
            return work(*arguments)
        finally:
            depth[0] -= 1
            if depth[0] == 0:
                config.rename(hidden)

    monkeypatch.setattr(asuser, "as_root", only_as_root)
    session = aws_root.root_session()
    assert session.get_scoped_config()["region"] == "eu-west-1"  # kept from the root read
    client = aws_root.client_as_root("bedrock-runtime")
    assert client.meta.region_name == "eu-west-1"
    assert client._request_signer._credentials.method == "calu-as-root"
