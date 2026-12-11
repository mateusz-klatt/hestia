"""Start the app in a test without its background database passes."""
from unittest import mock

from hestia.budget import api


def quiet_startup():
    """Skip the passes, such as receipt retention, that the app starts in background threads.

    A pass can still be running once the app has started. A test that writes then can find the database locked,
    or its rows changed.
    """
    return mock.patch.object(api, "_settled_thread", mock.AsyncMock())
