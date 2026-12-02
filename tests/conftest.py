"""Load shared fixture plugins before test modules import them."""

from pytest import register_assert_rewrite

register_assert_rewrite(
    "tests.fixtures.files", "tests.fixtures.services", "tests.fixtures.api_controller"
)

pytest_plugins = [
    "tests.fixtures.files",
    "tests.fixtures.services",
]
