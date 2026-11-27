# SPDX-License-Identifier: AGPL-3.0-or-later
"""Share the ``env`` / ``client`` fixtures of ``test_all.py`` with the other test modules."""

from test_all import client, env

__all__ = ["client", "env"]
