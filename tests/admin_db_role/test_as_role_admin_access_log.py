"""``tests/test_admin_access_log.py`` again, with the admin site on its restricted database role."""

import pytest

from tests.test_admin_access_log import *  # noqa: F403 -- the tests themselves, collected here a second time

pytestmark = pytest.mark.usefixtures("admin_requests_use_the_role")
