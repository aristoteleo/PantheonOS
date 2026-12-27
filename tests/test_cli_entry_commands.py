"""The `pantheon` entry point reaches the commands of its command table."""
import sys

import pantheon.__main__ as entry


def test_the_setup_command_runs_the_setup_wizard(monkeypatch):
    # A local import inside main() once took the name `setup`, and every
    # command of the table (ui, setup, store, ...) failed before it started.
    called = []
    monkeypatch.setattr(entry, "setup", lambda: called.append("setup"))
    monkeypatch.setattr(sys, "argv", ["pantheon", "setup"])

    entry.main()

    assert called == ["setup"]
