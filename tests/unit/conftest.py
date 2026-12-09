"""Fixtures of the unit layer."""

from pathlib import Path

import pytest

from calu.claude.sdk_runner import SdkRunner


@pytest.fixture(autouse=True)
def no_user_settings(tmp_path_factory: pytest.TempPathFactory, monkeypatch) -> Path:
    """Keep the SDK runner from reading the `~/.claude/settings.json` of whoever runs the tests.

    The runner inspects that file for sandbox entries before it starts and before a command
    runs. A unit test must give the same result on every machine, so the runner is pointed at
    an empty directory; a test that wants a user settings file sets `runner.home` itself.

    Returns:
        The empty directory that stands for the home directory.
    """
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setattr(SdkRunner, "home", home)
    return home


@pytest.fixture(autouse=True)
def isolated_container_registry(tmp_path_factory: pytest.TempPathFactory, monkeypatch) -> Path:
    """Point the registry of joined containers at a file of the test's own.

    `calu container join` and `calu upgrade` read and write it; without this a test would
    change the registry in the state directory of whoever runs the tests.

    Returns:
        The registry file's path; it does not exist until a test writes it.
    """
    from calu import container_registry

    path = tmp_path_factory.mktemp("state") / "calu" / container_registry.FILE_NAME
    monkeypatch.setattr(container_registry, "default_path", lambda: path)
    return path


@pytest.fixture(autouse=True)
def usual_umask():
    """Run every unit test with the umask 022, whatever the umask of whoever runs the tests.

    Tests compare the modes of files they create (644) and create socket directories that
    calu trusts only when nobody else may write them. Under a umask of 002 both would differ
    from what the tests assume. The umask is the process's; it is restored after the test.

    Yields:
        Nothing.
    """
    import os

    before = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(before)
