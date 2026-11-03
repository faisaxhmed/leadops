"""Install the network guard in Python child processes started by tests.

Tests put this directory on PYTHONPATH, so Python imports this module at startup.
"""

import network_guard

network_guard.install()
