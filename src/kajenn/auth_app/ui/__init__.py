# Copyright 2025 Softwell S.r.l.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""GramlotAuthApplication: the ``_auth`` application with its Gramlot pages at ``/_auth/ui``.

Optional. Install ``kajenn[auth-ui]``: the module imports ``gramlot`` and
``gramlot_py_server``. ``kajenn`` and ``kajenn.auth_app`` never import it.

Mount it in place of ``AuthApplicationBase``::

    applications.application(code="_auth", app_class=GramlotAuthApplication)

It is an ``AuthApplicationBase``: every route, store option and policy is the
same. It adds:

- ``/_auth/ui/`` — the administration page: users, groups, tags and API
  tokens. The page and each of its endpoints ask ``AUTH_ADMIN``.
- ``/_auth/ui/login`` — the public login dialog. It runs the two-step login
  of ``interactive_login`` on the browser session. With ``?embedded=1`` it
  runs inside the frame that the Kajenn adapter of ``gramlot-py-server``
  opens on a protected page, and posts the result to that page. Without it,
  it opens ``next`` (a local path) after a sign-in.
- ``login_dialog_url`` — ``/_auth/ui/login``. The Kajenn adapter of
  ``gramlot-py-server`` reads it: every ordinary Gramlot page of the site whose
  ``main`` answers ``not_authenticated`` opens this dialog.

The pages live in ``kajenn/auth_app/ui/pages``. They are served by
``AuthUiPages``, a ``gramlot_py_server.kajenn.Application`` that is not
mounted on the server: the ``ui`` route of this application hands it every
request below ``/_auth/ui``. A page reaches this application as
``self.application.auth_application`` and the Kajenn request of the current
call as ``self.application.current_request``. Endpoints call the same
operations as the JSON routes: the management sections and the login routes.
"""

from __future__ import annotations

from contextvars import ContextVar
from pathlib import Path
from typing import Any

from genro_routes import route
from gramlot_py_server import base
from gramlot_py_server.kajenn import LOGIN_MODULE
from gramlot_py_server.kajenn import Application as GramlotApplication

from kajenn.auth_app.auth_app import AuthApplicationBase

__all__ = ["AuthUiPages", "GramlotAuthApplication", "PAGES", "UI_SEGMENT"]

#: The directory of the Gramlot pages of ``/_auth/ui``.
PAGES = Path(__file__).with_name("pages")

#: The path segment of the pages below the mount of ``_auth``.
UI_SEGMENT = "ui"


class AuthUiPages(GramlotApplication):
    """The Gramlot pages of ``/_auth/ui``, served through the ``ui`` route of ``_auth``.

    Note:
        Parent (dual relationship): the ``GramlotAuthApplication``, stored as
        ``auth_application``. The server is the server of the parent.
    """

    def __init__(self, auth_application: GramlotAuthApplication) -> None:
        """Build the adapter over ``PAGES`` for ``auth_application``."""
        super().__init__(PAGES, code=f"{auth_application.code}_ui", mount="")
        self.auth_application = auth_application
        self._current_request: ContextVar[Any] = ContextVar("kajenn_auth_ui_request")

    @property
    def mount_path(self) -> str:
        """``/<mount of _auth>/ui``: the prefix of the browser URLs of the pages."""
        return f"/{self.auth_application.mount}/{UI_SEGMENT}"

    @property
    def raw_body(self) -> bool:
        """True: the rpc envelope reaches the pages as the bytes the browser sent."""
        return True

    @property
    def current_request(self) -> Any:
        """The Kajenn request of the call in progress."""
        return self._current_request.get()

    async def serve(self, request: Any, path: str, body_raw: bytes | None) -> Any:
        """Answer ``request`` for ``path``, the path below ``/_auth/ui``."""
        query = request.scope.get("query_string", b"").decode("latin-1")
        token = self._current_request.set(request)
        try:
            if path == LOGIN_MODULE and self.login_settings is not None:
                reply = self.page_module(request.method)
            elif path == "":
                reply = self.redirect(query)
            else:
                async with self._operation():
                    reply = await self.handle(
                        base.Request(
                            method=request.method,
                            path=path,
                            body=lambda: self.read_body(body_raw),
                            query=query,
                            content_type=str(request.content_type or ""),
                            owner=request.cookies.get(self.OWNER_COOKIE),
                            identity=request.avatar(),
                            if_none_match=self.raw_header(request, b"if-none-match"),
                            if_modified_since=self.raw_header(request, b"if-modified-since"),
                        )
                    )
        finally:
            self._current_request.reset(token)
        for name, value in reply.headers:
            request.response.set_header(name, value)
        request.response.status_code = reply.status
        return self.result_wrapper(reply.body, media_type=reply.content_type)


class GramlotAuthApplication(AuthApplicationBase):
    """The ``_auth`` application with the Gramlot pages of ``/_auth/ui`` (module doc)."""

    def __init__(
        self,
        login_icon: str | None = None,
        forgot_password_url: str | None = None,
        register_url: str | None = None,
        **kwargs: Any,
    ) -> None:
        """Build the application.

        Args:
            login_icon: URL of an image shown above the login form. None shows no image.
            forgot_password_url: URL of the "Forgot password?" link. None shows no link.
            register_url: URL of the "Register" link. None shows no link.
            **kwargs: The options of ``AuthApplicationBase``.
        """
        super().__init__(**kwargs)
        self.login_icon = login_icon
        self.forgot_password_url = forgot_password_url
        self.register_url = register_url
        self._ui_pages = AuthUiPages(self)

    @AuthApplicationBase.server.setter  # type: ignore[attr-defined]
    def server(self, value: Any) -> None:
        """Take ownership, then give the server to the pages adapter."""
        AuthApplicationBase.server.fset(self, value)  # type: ignore[attr-defined]
        self.ui_pages.server = value

    @property
    def ui_pages(self) -> AuthUiPages:
        """The adapter of the pages of ``/_auth/ui``."""
        return self._ui_pages

    @property
    def login_dialog_url(self) -> str:
        """The URL of the public login dialog: ``/<mount>/ui/login``."""
        return f"/{self.mount}/{UI_SEGMENT}/login"

    def raw_body_for_path(self, path: str) -> bool:
        """True below ``ui``: the pages read the rpc bytes; the JSON routes stay decoded."""
        return path.strip("/").split("/", 1)[0] == UI_SEGMENT or super().raw_body_for_path(path)

    @route(media_type="text/html")
    async def ui(self, *segments, _request=None, body_raw=None, **_query):  # type: ignore[no-untyped-def]
        """Every URL below ``/_auth/ui``: the pages, their assets and their rpc.

        Note:
            Route: GET|POST /_auth/ui/...
        """
        # Kajenn routes ``ui`` and ``ui/`` alike: the raw path tells them apart.
        slash = (_request.scope.get("raw_path") or b"").endswith(b"/")
        relative = "/" + "/".join(segments) if segments else ""
        if slash:
            relative = relative + "/" if segments else "/"
        return await self.ui_pages.serve(_request, relative, body_raw)

    async def on_startup(self) -> None:  # type: ignore[override]
        """Start the base application, then the uploads of the pages adapter."""
        super().on_startup()
        await self.ui_pages.on_startup()

    async def on_shutdown(self) -> None:
        """Stop the pages adapter."""
        await self.ui_pages.on_shutdown()
