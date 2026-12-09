from contextlib import AbstractContextManager
from typing import Any

from playwright.sync_api import Page


def saved(page: Page) -> AbstractContextManager[Any]:
    """
    Wait until the server has applied the change made inside the `with` block.
    The page shows a change before that, so a test uses this before it reloads the page.
    """
    return page.expect_response(
        lambda response: response.ok and response.request.method != "GET"
    )
