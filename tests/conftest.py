# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026 Tobias Heinrich
"""Default per-test timeout (R8-3). Several regressions in the lock/condition code only show up as a hang; with
``pytest-timeout`` (part of the ``dev`` extra) they fail in seconds instead of at the CI job timeout.
The plugin stays OPTIONAL: without it (plain venv) nothing is added, so ``-W error`` never sees an unknown
``timeout`` ini key or marker. An explicit ``--timeout``/``@pytest.mark.timeout`` still wins."""
import pytest

DEFAULT_TIMEOUT_S = 120


def pytest_collection_modifyitems(config, items):
    if not config.pluginmanager.hasplugin("timeout"):
        return
    for item in items:
        if item.get_closest_marker("timeout") is None:
            item.add_marker(pytest.mark.timeout(DEFAULT_TIMEOUT_S))
