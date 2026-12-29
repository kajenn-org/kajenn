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

"""The public login dialog of ``/_auth/ui/login`` (``kajenn.auth_app.ui``).

The page asks for the username and the password, then, when the user has
more than one group, for the active group. Its endpoints call the login routes
of the ``_auth`` application with the Kajenn request of the call, so the
session of the browser is the one that signs in, and the cookie token is
renewed by the session middleware. ``login.js`` holds the browser logic.

The page shows the login methods that ``login_methods`` answers. When the
password login is off, the page has no username, no password, no Sign in
command and no "Forgot password?" link. They stay while ``_temporary_admin``
exists, because that user signs in only with the password.
"""

from genro_bag import Bag
from gramlot import Page as BasePage, endpoint


class Page(BasePage):
    title = "Sign in"

    @property
    def auth(self):
        """The ``_auth`` application."""
        return self.application.auth_application

    @property
    def request(self):
        """The Kajenn request of this call."""
        return self.application.current_request

    def main(self, root):
        methods = self.auth.login_methods()["methods"]
        password_form = any(method["kind"] == "form" for method in methods)
        pane = root.main(datapath="login", class_="kajenn-auth-login")
        pane.dataSetter(".groupValues", "")
        pane.dataController(func="start", _onStart=True)
        card = pane.section(class_="kajenn-auth-card")
        if self.auth.login_icon:
            card.img(src=self.auth.login_icon, alt="", class_="kajenn-auth-icon", id="login-icon")
        card.h1("Sign in", id="login-title")
        signed = card.div(hidden="^.signedIn:=!{}", id="login-session")
        facts = signed.formlet(columns=1)
        facts.div("^.session.identity", lbl="User", id="login-session-identity")
        facts.div("^.session.group", lbl="Active group", id="login-session-group")
        signed.button("Sign out", id="login-sign-out").dataController(func="signOut")
        form = card.div(hidden="^.signedIn", id="login-form")
        if password_form:
            fields = form.formlet(columns=1)
            fields.textbox(value="^.identity", lbl="Username", id="login-identity",
                           autocomplete="username", hidden="^.choosing", disabled="^.busy")
            fields.passwordbox(value="^.password", lbl="Password", id="login-password",
                               autocomplete="current-password", hidden="^.choosing", disabled="^.busy")
            fields.filteringSelect(value="^.group", values="^.groupValues", lbl="Active group",
                                   id="login-group", hidden="^.choosing:=!{}", disabled="^.busy")
        form.p("^.error", role="alert", id="login-error", class_="kajenn-auth-error")
        actions = form.div(class_="kajenn-auth-actions", role="group", aria_label="Sign-in actions")
        actions.button("Cancel", id="login-cancel",
                       disabled="^.committing").dataController(func="cancel")
        if password_form:
            actions.button("Sign in", id="login-submit", disabled="^.busy").dataController(
                func="signIn", identity="=.identity", password="=.password", group="=.group")
        providers = [method for method in methods if method["kind"] != "form"]
        if providers:
            others = form.div(class_="kajenn-auth-providers", hidden="^.choosing", id="login-providers")
            for method in providers:
                others.button(method["label"], id=f"login-provider-{method['id']}").dataController(
                    func="openProvider", url=method["url"])
        links = [(label, url, link_id) for label, url, link_id in (
            ("Forgot password?", password_form and self.auth.forgot_password_url, "login-forgot"),
            ("Register", self.auth.register_url, "login-register")) if url]
        if links:
            bottom = form.div(class_="kajenn-auth-links", hidden="^.choosing", id="login-links")
            for label, url, link_id in links:
                bottom.a(label, href=url, target="_top", id=link_id)

    @endpoint
    async def session_state(self, **kwargs):
        """``{identity, group}`` of the browser session; both empty when anonymous."""
        avatar = self.request.avatar()
        return Bag({"identity": avatar.identity if avatar else "",
                    "group": (avatar.group or "") if avatar else ""})

    @endpoint
    async def check_credentials(self, identity="", password="", **kwargs):
        """Step 1: verify the password; the challenge and the group choice, or an error."""
        answer = await self.auth.login(identity=identity or "", password=password or "",
                                       check_only=True, _request=self.request)
        if "error" in answer:
            return Bag({"error": answer["error"]})
        groups = answer["groups"]
        return Bag({"challenge": answer["challenge"], "groups": ",".join(groups),
                    "groupValues": ",".join(f"{code}:{code}" for code in groups)})

    @endpoint
    async def confirm_group(self, challenge="", group="", **kwargs):
        """Step 2: confirm the pending login with the chosen group."""
        answer = await self.auth.confirm_login(challenge=challenge or "", group=group or "",
                                               _request=self.request)
        if "error" in answer:
            return Bag({"error": answer["error"], "retry": answer["error"] == "Select a group"})
        return Bag({"identity": answer["identity"], "group": answer["group"] or ""})

    @endpoint
    async def cancel_attempt(self, challenge="", **kwargs):
        """Delete the pending login of ``challenge``."""
        return self.auth.cancel_login(challenge=challenge or "", _request=self.request)["cancelled"]

    @endpoint
    async def sign_out(self, **kwargs):
        """Close the browser session."""
        self.auth.logout(_request=self.request)
        return True
