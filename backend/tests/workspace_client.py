from fastapi.testclient import TestClient as FastAPITestClient

from fulcrum.storage.workspace import LEGACY_WORKSPACE_ID
from fulcrum.workspaces.api import COOKIE
from fulcrum.workspaces.migration import migrate


class TestClient(FastAPITestClient):
    """Run existing API scenarios through an authenticated test workspace."""

    __test__ = False

    def __init__(self, app, **options):
        super().__init__(app, base_url="https://testserver", headers={"X-Fulcrum-Request": "1"}, **options)

    def __enter__(self):
        super().__enter__()
        try:
            migrate(self.app.state.database_engine)
            store = self.app.state.access_store
            token = store.start_session("owner", "test-password-only")
            if token is None:
                store.create_user("owner", "test-password-only", own_workspace=LEGACY_WORKSPACE_ID)
                token = store.start_session("owner", "test-password-only")
            self.cookies.set(COOKIE, token)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def request(self, method, url, **options):
        if str(url).startswith(("/routing/", "/billing/", "/experiments", "/overview/", "/models", "/benchmarks")):
            url = f"/workspaces/{LEGACY_WORKSPACE_ID}{url}"
        return super().request(method, url, **options)
