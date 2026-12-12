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

"""The administration page of ``/_auth/ui/``: users, groups, tags and API tokens.

The page and every endpoint ask ``AUTH_ADMIN`` (``pageAuthTags``). Each
endpoint calls the operation of the management section that the JSON route
calls, so the same checks, the same refusals and the same invalidation of the
credential cache apply. ``index.js`` holds the browser logic.

Each tab is a list (``frameGrid``) and a form of the selected record. A
selection loads the record from the store. Save sends the values of the form;
a refused save keeps the form as it is and shows the error. A delete asks for
a confirmation that names its consequence.
"""

import datetime
import time

from genro_bag import Bag
from gramlot import Page as BasePage, endpoint

from kajenn.auth_app.auth_app import RULE_KEYWORDS, RULE_NAME
from kajenn.auth_app.auth_sections.tags_section import ADMIN_TAG

USER_STATUSES = "confirmed:Confirmed,waiting:Waiting,banned:Banned"


def codes(value):
    """A list of codes from the comma-separated value of a multiple choice."""
    if not value:
        return []
    return [code for code in str(value).split(",") if code]


def rows_of(records, fields):
    """A Bag of grid rows ``r0``, ``r1``... with ``fields`` of each record as attributes."""
    rows = Bag()
    for index, record in enumerate(records):
        rows.set_item(f"r{index}", None, _attributes={
            field: ", ".join(value) if isinstance(value, list) else value
            for field, value in ((field, record.get(field)) for field in fields)
        })
    return rows


def answer_of(result):
    """The Bag answer of a management result: ``error``, or ``ok`` true."""
    if isinstance(result, dict) and "error" in result:
        return Bag({"error": result["error"], "ok": False})
    return Bag({"ok": True})


class Page(BasePage):
    title = "Authentication"

    def pageAuthTags(self):
        return ADMIN_TAG

    def write_answer(self, result):
        """The answer of a write. ``signed_out`` is true when the write removed the caller.

        The first permanent administrator removes ``_temporary_admin``: its session ends.
        """
        answer = answer_of(result)
        if self.store.get_user(self.request_identity.identity) is None:
            answer["signed_out"] = True
        return answer

    @property
    def auth(self):
        """The ``_auth`` application."""
        return self.application.auth_application

    @property
    def store(self):
        """The AuthStore of the ``_auth`` application."""
        return self.auth.store

    def section(self, name):
        """The management section ``name`` of ``_auth``."""
        return self.auth.sections[name]

    # ── layout ─────────────────────────────────────────────────────────

    def main(self, root):
        frame = root.framePane(datapath="auth", height="100vh", class_="kajenn-auth-admin")
        top = frame.top.menu(presentation="bar", aria_label="Session")
        top.menuline(group=True).div("Authentication", class_="kajenn-auth-brand")
        top.spacer(flex=1)
        session = top.menuline(group=True)
        session.div(f"{self.request_identity.identity} · {self.request_identity.group or '—'}",
                    id="admin-identity")
        session.button("Sign out", id="admin-sign-out").dataController(func="signOut")
        frame.dataSetter("choices", Bag({"groups": "", "tags": "", "users": ""}))
        frame.dataRpc("choices", result_path="choices", _init=True, _fired="^auth.reloadChoices")
        tabs = frame.center.tabContainer(height="100%")
        self.users_tab(tabs.contentPane(title="Users", datapath="users", node_label="users"))
        self.groups_tab(tabs.contentPane(title="Groups", datapath="groups", node_label="groups"))
        self.tags_tab(tabs.contentPane(title="Tags", datapath="tags", node_label="tags"))
        self.tokens_tab(tabs.contentPane(title="API tokens", datapath="tokens", node_label="tokens"))

    def record_list(self, pane, kind, key, columns, new_caption):
        """The list of a tab: a grid with search, a New command and the load of the selection.

        ``kind`` names the endpoints ``<kind>_rows`` and ``<kind>_record``. A double click on
        a row, or New, opens the form of the record in a dialog; the method returns its pane.
        """
        pane.dataSetter(".rows", Bag())
        pane.dataSetter(".record", Bag())
        pane.dataRpc(f"{kind}_rows", result_path=".rows", _init=True, _fired="^.reload")
        pane.dataRpc(f"{kind}_record", result_path=".record", key="^.selected")
        pane.dataSetter(".editing", False)
        layout = pane.div(class_="kajenn-auth-list", connect_ondblclick="openRecord")
        grid = layout.frameGrid(storepath=".rows", rowMode="attributes", selectionMode="single",
                                searchOn=True, height="100%", **{f"selected_{key}": "^.selected"},
                                emptyText="No records")
        struct = grid.grid.struct()
        for field, name, width in columns:
            struct.column(field, name=name, width=width)
        new = grid.top.menuline(group=True).button(new_caption, id=f"{kind}-new")
        new.dataController(func="newRecord", kind=kind)
        window = pane.dialog(title="^.record.title", open="^.editing", width="34rem",
                             autoSize="height", id=f"{kind}-dialog")
        return window.frame.center.contentPane(padding="12px", overflow="auto",
                                               class_="kajenn-auth-detail")

    def feedback(self, detail):
        detail.p("^.error", role="alert", class_="kajenn-auth-error")
        detail.p("^.notice", role="status", class_="kajenn-auth-notice")

    def users_tab(self, pane):
        detail = self.record_list(pane, "user", "identity", (
            ("identity", "User", "150px"), ("status", "Status", "100px"),
            ("groups", "Groups", "180px"), ("tags", "Personal tags", "180px")), "New user")
        form = detail.formlet(datapath=".record", columns=1, hidden="^.loaded:=!{}")
        form.textbox(value="^.identity", lbl="Username", id="user-identity", disabled="^.locked")
        form.textbox(value="^.email", lbl="Email", id="user-email")
        form.filteringSelect(value="^.status", values=USER_STATUSES, lbl="Status", id="user-status")
        form.checkBoxText(value="^.groups", values="^choices.groups", popup=True, lbl="Groups",
                          id="user-groups")
        form.filteringSelect(value="^.primary_group", values="^choices.groups", lbl="Primary group",
                             id="user-primary-group")
        form.checkBoxText(value="^.tags", values="^choices.tags", popup=True, lbl="Personal tags",
                          id="user-tags")
        form.div("^.effective", lbl="Tags through the primary group", id="user-effective")
        form.passwordbox(value="^.password", lbl="Password", id="user-password",
                         autocomplete="new-password")
        form.passwordbox(value="^.password_confirm", lbl="Confirm password",
                         id="user-password-confirm", autocomplete="new-password")
        actions = detail.div(class_="kajenn-auth-actions", hidden="^.record.loaded:=!{}")
        actions.button("Save", id="user-save", disabled="^.busy").dataController(
            func="saveUser", record="=.record")
        actions.button("Set password", id="user-set-password", disabled="^.record.locked:=!{}"
                       ).dataController(func="setPassword", record="=.record")
        actions.button("Delete", id="user-delete", disabled="^.record.locked:=!{}").dataRpc(
            "user_delete", identity="=.record.identity", result_path=".deleted",
            _ask=dict(title="Delete user",
                      msg="Delete {identity}? Its API tokens are deleted too and its sessions end."))
        pane.dataController(func="afterDelete", kind="user", result="^.deleted")
        self.feedback(detail)

    def groups_tab(self, pane):
        detail = self.record_list(pane, "group", "code", (
            ("code", "Group", "150px"), ("tags", "Tags", "220px"),
            ("members", "Members", "220px")), "New group")
        form = detail.formlet(datapath=".record", columns=1, hidden="^.loaded:=!{}")
        form.textbox(value="^.code", lbl="Code", id="group-code", disabled="^.locked")
        form.textbox(value="^.description", lbl="Description", id="group-description")
        form.checkBoxText(value="^.tags", values="^choices.tags", popup=True, lbl="Tags",
                          id="group-tags")
        form.checkBoxText(value="^.members", values="^choices.users", popup=True, lbl="Members",
                          id="group-members")
        actions = detail.div(class_="kajenn-auth-actions", hidden="^.record.loaded:=!{}")
        actions.button("Save", id="group-save", disabled="^.busy").dataController(
            func="saveGroup", record="=.record")
        actions.button("Delete", id="group-delete", disabled="^.record.locked:=!{}").dataRpc(
            "group_delete", code="=.record.code", result_path=".deleted",
            _ask=dict(title="Delete group",
                      msg="Delete the group {code}? A group with members cannot be deleted."))
        pane.dataController(func="afterDelete", kind="group", result="^.deleted")
        self.feedback(detail)

    def tags_tab(self, pane):
        detail = self.record_list(pane, "tag", "code", (
            ("code", "Tag", "150px"), ("description", "Description", "220px"),
            ("owner", "Declared by", "110px"), ("used_by", "Assigned to", "220px")), "New tag")
        form = detail.formlet(datapath=".record", columns=1, hidden="^.loaded:=!{}")
        form.textbox(value="^.code", lbl="Code", id="tag-code", disabled="^.locked")
        form.textbox(value="^.description", lbl="Description", id="tag-description")
        form.filteringSelect(value="^.parent", values="^choices.tags", lbl="Parent",
                             id="tag-parent")
        form.div("^.used_by", lbl="Assigned to", id="tag-used-by")
        actions = detail.div(class_="kajenn-auth-actions", hidden="^.record.loaded:=!{}")
        actions.button("Save", id="tag-save", disabled="^.busy").dataController(
            func="saveTag", record="=.record")
        actions.button("Delete", id="tag-delete", disabled="^.record.deletable:=!{}").dataRpc(
            "tag_delete", code="=.record.code", result_path=".deleted",
            _ask=dict(title="Delete tag", msg="Delete the tag {code}? Nobody holds it."))
        pane.dataController(func="afterDelete", kind="tag", result="^.deleted")
        self.feedback(detail)

    def tokens_tab(self, pane):
        detail = self.record_list(pane, "token", "key_id", (
            ("key_id", "Key", "150px"), ("user", "User", "120px"), ("tags", "Tags", "180px"),
            ("expires", "Expires", "150px"), ("state", "State", "90px")), "Issue token")
        form = detail.formlet(datapath=".record", columns=1, hidden="^.loaded:=!{}")
        form.filteringSelect(value="^.user", values="^choices.users", lbl="User", id="token-user",
                             disabled="^.locked")
        form.checkbox(value="^.all_tags", label="Every tag of the user", id="token-all-tags",
                      disabled="^.locked")
        form.checkBoxText(value="^.tags", values="^choices.tags", popup=True, lbl="Tags",
                          id="token-tags", disabled="^.locked")
        form.textbox(value="^.expires", lbl="Expires (YYYY-MM-DD HH:MM, empty: never)",
                     id="token-expires", disabled="^.locked")
        form.div("^.state", lbl="State", id="token-state")
        issued = detail.section(class_="kajenn-auth-secret", hidden="^.issued:=!{}")
        issued.p("Copy the key now. It is shown only once.")
        issued.code("^.issued", id="token-secret")
        actions = detail.div(class_="kajenn-auth-actions", hidden="^.record.loaded:=!{}")
        actions.button("Issue", id="token-issue", hidden="^.record.locked",
                       disabled="^.busy").dataController(func="issueToken", record="=.record")
        actions.button("Revoke", id="token-revoke", disabled="^.record.revocable:=!{}").dataRpc(
            "token_revoke", key_id="=.record.key_id", result_path=".deleted",
            _ask=dict(title="Revoke token", msg="Revoke the key {key_id}? It stops working at once."))
        actions.button("Delete", id="token-delete", disabled="^.record.locked:=!{}").dataRpc(
            "token_delete", key_id="=.record.key_id", result_path=".deleted",
            _ask=dict(title="Delete token", msg="Delete the key {key_id}? It stops working at once."))
        pane.dataController(func="afterDelete", kind="token", result="^.deleted")
        pane.dataController(func="clearIssued", selected="^.selected")
        self.feedback(detail)

    # ── shared choices ─────────────────────────────────────────────────

    @endpoint
    def choices(self, **kwargs):
        """The value lists of the choices: groups, tags, users (``code:caption,...``)."""
        return Bag({
            "groups": ",".join(f"{g['code']}:{g['code']}" for g in self.store.group_list),
            "tags": ",".join(f"{t['code']}:{t['code']}" for t in self.store.tag_list),
            "users": ",".join(f"{u['identity']}:{u['identity']}" for u in self.store.user_list
                              if not u.get("system")),
        })

    # ── users ──────────────────────────────────────────────────────────

    @endpoint
    def user_rows(self, **kwargs):
        users = self.section("users").user_list()["users"]
        return rows_of(sorted(users, key=lambda u: u["identity"]),
                       ("identity", "status", "groups", "tags"))

    @endpoint
    def user_record(self, key=None, **kwargs):
        if not key:
            return Bag({"loaded": False})
        record = self.section("users").get(identity=key)
        if "error" in record:
            return Bag({"loaded": False, "error": record["error"]})
        try:
            effective = ", ".join(self.store.get_user_tags(key))
        except ValueError:
            effective = ""
        return Bag({
            "loaded": True, "locked": True, "title": f"User {key}",
            "identity": key, "email": record.get("email") or "",
            "status": record.get("status"), "groups": ",".join(record.get("groups", [])),
            "primary_group": record.get("primary_group") or "",
            "tags": ",".join(record.get("tags", [])), "effective": effective,
            "system": bool(record.get("system")), "password": "", "password_confirm": "",
        })

    def first_admin_refusal(self, body):
        """The refusal of a user that would be the first administrator and could not sign in.

        With no administrator other than ``_temporary_admin``, a user that would
        hold ``AUTH_ADMIN`` must have status ``confirmed`` and a password.
        """
        if self.auth.has_admin:
            return None
        grants = set(body.get("tags", []))
        for code in body.get("groups", []):
            grants.update((self.store.get_group(code) or {}).get("tags", []))
        if ADMIN_TAG not in grants:
            return None
        if body.get("status") != "confirmed" or not body.get("has_password"):
            return ("The first administrator needs the status confirmed and a password: "
                    "without them nobody can sign in when the temporary administrator is removed.")
        return None

    @endpoint
    async def user_save(self, record=None, **kwargs):
        record = record or Bag()
        identity = (record["identity"] or "").strip()
        body = {
            "email": record["email"] or None,
            "status": record["status"] or "confirmed",
            "groups": codes(record["groups"]),
            "primary_group": record["primary_group"] or None,
            "tags": codes(record["tags"]),
        }
        users = self.section("users")
        if record["locked"]:
            existing = self.store.get_user(identity) or {}
            refusal = self.first_admin_refusal(
                {**body, "has_password": bool(existing.get("password_hash"))})
            if refusal:
                return Bag({"error": refusal, "ok": False})
            return self.write_answer(await users.save(identity=identity, body_data=body))
        password = record["password"] or ""
        refusal = self.first_admin_refusal({**body, "has_password": bool(password)})
        if refusal:
            return Bag({"error": refusal, "ok": False})
        if password or record["password_confirm"]:
            body.update(password=password, password_confirm=record["password_confirm"] or "")
        return self.write_answer(await users.create_user(identity=identity, body_data=body))

    @endpoint
    async def user_password(self, identity=None, password=None, password_confirm=None, **kwargs):
        if not password:
            return Bag({"error": "Enter the new password and its confirmation", "ok": False})
        return self.write_answer(await self.section("users").set_password(
            identity=identity or "",
            body_data={"password": password, "password_confirm": password_confirm or ""}))

    @endpoint
    async def user_delete(self, identity=None, **kwargs):
        if identity == self.request_identity.identity:
            return Bag({"error": "You cannot delete the user you are signed in with", "ok": False})
        return self.write_answer(await self.section("users").delete(identity=identity or ""))

    # ── groups ─────────────────────────────────────────────────────────

    def members_of(self, code):
        return [u["identity"] for u in self.store.user_list if code in u.get("groups", [])]

    @endpoint
    def group_rows(self, **kwargs):
        groups = sorted(self.section("groups").group_list()["groups"], key=lambda g: g["code"])
        return rows_of([{**g, "members": self.members_of(g["code"])} for g in groups],
                       ("code", "tags", "members"))

    @endpoint
    def group_record(self, key=None, **kwargs):
        if not key:
            return Bag({"loaded": False})
        record = self.section("groups").get(code=key)
        if "error" in record:
            return Bag({"loaded": False, "error": record["error"]})
        return Bag({
            "loaded": True, "locked": True, "title": f"Group {key}", "code": key,
            "description": record.get("description") or "",
            "tags": ",".join(record.get("tags", [])), "members": ",".join(self.members_of(key)),
        })

    @endpoint
    async def group_save(self, record=None, **kwargs):
        record = record or Bag()
        code = (record["code"] or "").strip()
        groups = self.section("groups")
        body = {"tags": codes(record["tags"]), "description": record["description"] or ""}
        if record["locked"]:
            result = await groups.save(code=code, body_data=body)
        else:
            result = await groups.create_group(code=code, body_data=body)
        if "error" in result:
            return self.write_answer(result)
        return self.write_answer(await self.save_members(code, set(codes(record["members"]))))

    async def save_members(self, code, members):
        """Add ``code`` to the users in ``members`` and remove it from the others, as users.save does."""
        users = self.section("users")
        for user in self.store.user_list:
            groups = list(user.get("groups", []))
            if (code in groups) == (user["identity"] in members):
                continue
            if user["identity"] in members:
                groups.append(code)
                body = {"groups": groups}
            else:
                groups.remove(code)
                primary = user.get("primary_group")
                body = {"groups": groups, "primary_group": None if primary == code else primary}
            result = await users.save(identity=user["identity"], body_data=body)
            if "error" in result:
                return result
        return {}

    @endpoint
    async def group_delete(self, code=None, **kwargs):
        return self.write_answer(await self.section("groups").delete(code=code or ""))

    # ── tags ───────────────────────────────────────────────────────────

    def holders_of(self, code):
        users = [u["identity"] for u in self.store.user_list if code in u.get("tags", [])]
        groups = [f"group {g['code']}" for g in self.store.group_list if code in g.get("tags", [])]
        tokens = [f"token {t['key_id']}" for t in self.store.token_list
                  if isinstance(t.get("tags"), list) and code in t["tags"]]
        return users + groups + tokens

    @endpoint
    def tag_rows(self, **kwargs):
        tags = sorted(self.section("tags").tag_list()["tags"], key=lambda t: t["code"])
        return rows_of([{**t, "used_by": self.holders_of(t["code"])} for t in tags],
                       ("code", "description", "owner", "used_by"))

    @endpoint
    def tag_record(self, key=None, **kwargs):
        if not key:
            return Bag({"loaded": False})
        record = self.section("tags").get(code=key)
        if "error" in record:
            return Bag({"loaded": False, "error": record["error"]})
        holders = self.holders_of(key)
        return Bag({
            "loaded": True, "locked": True, "title": f"Tag {key}", "code": key,
            "description": record.get("description") or "", "parent": record.get("parent") or "",
            "used_by": ", ".join(holders) or "—",
            "deletable": not holders and not record.get("owner"),
        })

    @endpoint
    def tag_save(self, record=None, **kwargs):
        record = record or Bag()
        code = (record["code"] or "").strip()
        tags = self.section("tags")
        body = {"description": record["description"] or "", "parent": record["parent"] or None}
        if body["parent"] == code:
            return Bag({"error": "A tag cannot be its own parent", "ok": False})
        if record["locked"]:
            return self.write_answer(tags.save(code=code, body_data=body))
        refusal = self.tag_code_refusal(code)
        if refusal:
            return Bag({"error": refusal, "ok": False})
        return self.write_answer(tags.create_tag(code=code, body_data=body))

    @staticmethod
    def tag_code_refusal(code):
        """The refusal of a tag code that an auth rule cannot name, else None."""
        if not RULE_NAME.fullmatch(code) or code.lower() in RULE_KEYWORDS:
            return "A tag code is letters, digits and _, starts with a letter or _, and is not and, or, not"
        return None

    @endpoint
    def tag_delete(self, code=None, **kwargs):
        holders = self.holders_of(code or "")
        if holders:
            return Bag({"error": f"The tag is assigned to {', '.join(holders)}", "ok": False})
        return self.write_answer(self.section("tags").delete(code=code or ""))

    # ── tokens ─────────────────────────────────────────────────────────

    @staticmethod
    def token_state(token):
        if not token.get("enabled", True):
            return "revoked"
        expires = token.get("expires_at")
        if expires is not None and expires <= time.time():
            return "expired"
        return "active"

    @staticmethod
    def expiry_text(expires):
        if expires is None:
            return "never"
        return datetime.datetime.fromtimestamp(expires).strftime("%Y-%m-%d %H:%M")

    @endpoint
    def token_rows(self, **kwargs):
        tokens = self.section("tokens").token_list()["tokens"]
        return rows_of([{**t, "tags": t["tags"] if isinstance(t["tags"], list) else ["every tag"],
                         "expires": self.expiry_text(t.get("expires_at")),
                         "state": self.token_state(t)} for t in tokens],
                       ("key_id", "user", "tags", "expires", "state"))

    @endpoint
    def token_record(self, key=None, **kwargs):
        if not key:
            return Bag({"loaded": False})
        token = self.store.get_token(key)
        if token is None:
            return Bag({"loaded": False, "error": f"No such token: {key}"})
        state = self.token_state(token)
        return Bag({
            "loaded": True, "locked": True, "title": f"Token {key}", "key_id": key,
            "user": token["user"], "all_tags": token["tags"] == "*",
            "tags": "" if token["tags"] == "*" else ",".join(token["tags"]),
            "expires": "" if token.get("expires_at") is None else self.expiry_text(token["expires_at"]),
            "state": state, "revocable": state == "active",
        })

    @endpoint
    def token_issue(self, record=None, **kwargs):
        record = record or Bag()
        expires_at = None
        if record["expires"]:
            try:
                expires_at = datetime.datetime.strptime(
                    str(record["expires"]).strip(), "%Y-%m-%d %H:%M").timestamp()
            except ValueError:
                return Bag({"error": "Write the expiry as YYYY-MM-DD HH:MM", "ok": False})
        tags = "*" if record["all_tags"] else codes(record["tags"])
        result = self.section("tokens").issue(
            body_data={"user": record["user"] or "", "tags": tags, "expires_at": expires_at})
        if "error" in result:
            return self.write_answer(result)
        return Bag({"ok": True, "key": result["key"]})

    @endpoint
    async def token_revoke(self, key_id=None, **kwargs):
        result = await self.section("tokens").revoke(key_id=key_id or "")
        if not result["revoked"]:
            return Bag({"error": f"No active token {key_id}", "ok": False})
        return self.write_answer(result)

    @endpoint
    async def token_delete(self, key_id=None, **kwargs):
        result = await self.section("tokens").delete(key_id=key_id or "")
        if not result["deleted"]:
            return Bag({"error": f"No such token: {key_id}", "ok": False})
        return self.write_answer(result)

    @endpoint
    async def sign_out(self, **kwargs):
        """Close the browser session."""
        self.auth.logout(_request=self.application.current_request)
        return True
