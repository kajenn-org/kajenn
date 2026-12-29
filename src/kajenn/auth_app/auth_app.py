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

"""AuthApplicationBase: the authentication application, mounted at ``/_auth``.

``AuthApplicationBase`` is a ``RoutedApplication`` with the fixed code and
mount ``_auth``. It mounts as is: the server never adds it on its own, a site
declares it. It owns the ``AuthStore`` of users, groups, tags and tokens and
answers every entry point of authentication. A subclass replaces the methods
it wants; ``verify_credential`` is the one that verifies a presented
credential.

Configuration, under the application element (``AuthApplicationGrammar``)::

    auth_app = applications.application(
        app_class=AuthApplicationBase, code="_auth", cache_ttl=300
    )
    auth_app.store(store_class=FileAuthStore, prefix="auth")
    auth_app.login(max_attempts=5, backoff=30)
    auth_app.oidc().provider(
        code="google",
        issuer="https://accounts.example.com",
        client_id="client-123",
        client_secret=EnvResolver("GOOGLE_CLIENT_SECRET"),
    )
    auth_app.self_registration(status="waiting", tags=["GUEST"])

- ``cache_ttl`` — an attribute of the application element: the seconds the
  server keeps an answer of ``authenticate`` and ``avatar`` cached, default
  300; ``0`` disables the cache. The server reads it from the mounted
  application. A hand-built server passes the same value as the ``cache_ttl``
  kwarg.
- ``store(store_class=None, **params)`` — the application builds
  ``store_class(server.storage, **params)``; ``FileAuthStore`` when
  ``store_class`` is omitted. Without the word: ``FileAuthStore(server.storage)``.
  A hand-built server passes the same dict as the ``store`` kwarg. The store
  is built on first use: a server without storage raises ``RuntimeError``.
  The optional AsqueelAuthStore instead borrows the configured database
  during server construction, before any remote applications start.
- ``login(max_attempts, backoff, password)`` — the lockout policy, defaults 5
  attempts and 30 seconds. ``password=False`` turns the password login off:
  ``/_auth/login`` and an ``Authorization: Basic`` header refuse every
  identity except ``_temporary_admin`` while its record exists, and
  ``login_methods`` lists the password form only then. ``gak_`` tokens stay
  valid. Without the attribute the password login is on. A hand-built server
  passes the same dict as the ``login`` kwarg.
- ``oidc()`` with one ``provider(code, issuer, client_id, client_secret,
  scopes)`` per external provider; ``client_secret`` is optional and is
  written as a resolver; ``scopes`` defaults to ``openid email profile``. Each
  provider registers an ``OidcMethod`` with id ``oidc:<code>`` and routes
  ``/_auth/oidc:<code>/start`` and ``/_auth/oidc:<code>/callback`` (see
  ``oidc_method``). Without a provider no OIDC route exists. A hand-built
  server passes ``oidc={code: {issuer, client_id, ...}}``. The callback url
  handed to the provider is absolute, built on the server's ``external_url``:
  both routes require the ``external_links`` capability and are not available
  on a server without ``external_url``.
- ``self_registration(status, tags)`` — what happens to a user an external
  provider recognises and the store does not have: a record is written with
  that ``status`` and those ``tags``. One setting for every provider. Without
  the word such a login is refused. A setting whose ``status`` is not a user
  status is not applied: self registration stays off and a warning is logged.
  A hand-built server passes the same dict as the ``self_registration`` kwarg.

Credentials accepted: a password, through ``/_auth/login`` or an
``Authorization: Basic`` header, and a ``gak_`` token as
``Authorization: Bearer``. Nothing else.

Routes called by the server, reachable only through the KajennBus (an HTTP
caller gets 403):

- ``authenticate(credential, channel)`` — answers
  ``{identity, group, tags, data, valid_until}`` from ``verify_credential``;
  an invalid credential raises ``HTTPUnauthorized`` (401);
- ``forget_credential(credential)`` — drops the cached avatars of
  ``credential`` in the server and in every joined process;
  answers ``{"status": "ok"}``;
- ``avatar(identity, group)`` — answers ``{identity, group, tags, data,
  valid_until}`` for an identity and a group; an empty ``group`` means the
  user's primary group. An unknown identity, a user whose status does not
  authenticate and a group the user does not belong to raise
  ``HTTPUnauthorized``.

Routes called by a client:

- ``login(identity, password, group, check_only)`` — POST only. Verifies the
  password and attaches the ``Avatar`` to the request's session. The session
  keeps its id and gets a new cookie token at the end of the request
  (``SessionMiddleware``). ``group`` is optional: empty means the user's
  primary group. Success answers ``{identity, group, tags, groups}``,
  ``groups`` being every group of the user. A refusal answers
  ``{"error": ...}`` and attaches nothing: missing identity or password, wrong
  credentials, an active lockout, a group the user does not belong to. With
  ``check_only`` true nothing is attached: the answer starts the two-step
  login of an interactive client (``interactive_login``);
- ``confirm_login(challenge, group)`` and ``cancel_login(challenge)`` — POST
  only, the second step of the two-step login and its cancel
  (``interactive_login``);
- ``logout`` — POST only. Deletes the session of the request, the one its
  cookie names; answers ``{"status": "ok"}``;
- ``session_state`` — ``{identity, group}`` of the request's session, both
  None when it is anonymous;
- ``login_methods`` — public: ``{"methods": [descriptor, ...]}`` from the
  registry of login methods: ``PasswordMethod`` first, then one ``OidcMethod``
  per declared provider. On a server without ``external_url`` the OIDC
  providers are left out (``external_links`` capability).

Management, every route asking ``AUTH_ADMIN``: ``/_auth/users/...``,
``/_auth/groups/...``, ``/_auth/tags/...``, ``/_auth/tokens/...`` (see
``auth_sections``). Assigning a tag that has no record is refused.

Declared records: at startup the application reads ``declared_tags`` and
``system_users`` of every application of the server, itself included
(``AUTH_ADMIN``), and creates the records that do not exist
(``create_declared_records``). It does the same for an application written in
the live configuration later, and the server asks it for an application with
a ``spawner`` when its process joins. A tag record has the code as declared
and ``owner`` the application code; a system user has ``system`` true and no
token. An existing record is left as it is; a record
whose declaration disappears stays. A declaration comes from an application,
for one with a ``spawner`` across the ``joined`` call: an entry with a wrong
type, or a tag code an auth rule cannot hold, is not written and a warning is
logged.

Temporary administrator: the identity ``_temporary_admin``
(``TEMPORARY_ADMIN``), the way into a site that has no administrator. At
startup, after the declared records, the application looks for an
administrator: a user other than ``_temporary_admin``, with status
``confirmed`` and ``system`` false, that holds ``AUTH_ADMIN`` among its own
tags or among the tags of any of its groups. Without one it writes the record
of ``_temporary_admin`` (tags ``["AUTH_ADMIN"]``, status ``confirmed``,
``system`` false, no group, no email, no external id) with a password
generated at every startup, and logs one warning line that carries the
identity and the password. The password is stored only as its hash; no other
line, answer or record carries it. A restart in which the record still exists
writes it again with a new password: the password of the previous log stops
working. With an administrator the record is deleted and no password is
generated. After every write of the ``users`` and ``groups`` management
sections the application looks again (``remove_temporary_admin``): when an
administrator exists it deletes the record and empties the credential cache
of the server and of every joined process, so the password, the sessions and
the tokens of ``_temporary_admin`` stop working at once. Otherwise the
management treats ``_temporary_admin`` as any user. A store that cannot be
built or written at startup writes nothing and a warning is logged, as for the
declared records.

``group`` in every answer is the active group: the one asked for, else the
user's primary group, ``None`` when the user has none. The tags are the
user's own tags plus those of the active group (``AuthStore.get_user_tags``);
for a token they come from ``AuthStore.verify_token``.

Lockout: a password check through ``login`` or a ``Basic`` header shares one
counter in a separate ``login_failures`` record keyed by identity
(``failed_attempts``, ``last_failed_at``). After
``max_attempts`` consecutive failures the identity is refused for
``backoff * 2**(failed_attempts - max_attempts)`` seconds from the last
failure; a refused attempt does not touch the counter; a success resets it.
An identity without a record has no counter.

Browser origin: every request this application executes passes
``interactive_login.cross_origin_refusal`` first. A refused request answers 403
and no handler runs.

Handlers that need the live request declare an unannotated ``_request``
parameter, injected per dispatch.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import re
import secrets
import time
from typing import Any, ClassVar

from genro_bag import BagResolver
from genro_builders.builder import element
from genro_routes import RoutingClass, route
from genro_storage.exceptions import StorageError

from kajenn.application import ApplicationGrammar
from kajenn.auth.mixin import AUTHENTICATION_CODE, DEFAULT_CREDENTIAL_CACHE_TTL
from kajenn.exceptions import HTTPForbidden, HTTPUnauthorized
from kajenn.request import Request
from kajenn.routed_application import RoutedApplication
from kajenn.session import Avatar

from .asqueel_store import AsqueelAuthStore
from .auth_method import AuthMethod, AuthMethodRegistry, PasswordMethod
from .auth_sections import GroupsSection, TagsSection, TokensSection, UsersSection
from .auth_sections.tags_section import ADMIN_TAG, NEW_TAG_DEFAULTS
from .auth_store import (
    AUTHENTICATING_STATUS,
    PERSON_FIELDS,
    TEMPORARY_ADMIN,
    TOKEN_PREFIX,
    USER_STATUSES,
    AuthStore,
    FileAuthStore,
)
from .interactive_login import PendingLogin, cross_origin_refusal
from .oidc_method import OidcMethod

__all__ = ["AuthApplicationBase", "AuthApplicationGrammar"]

#: The ``scheme`` labels a credential check takes from its header word.
HEADER_SCHEMES = frozenset({"basic", "bearer"})

OTHER_SCHEME = "other"
API_KEY_SCHEME = "api_key"
JWT_SCHEME = "jwt"
JWT_PARTS = 3


def credential_scheme(credential: str) -> str:
    """The ``scheme`` label of a credential checked by ``_auth.verify_credential``.

    Both outcomes use the form of the ``Authorization`` value.

    A bearer token starting with ``gak_`` is ``api_key``; a bearer token of
    three dot-separated parts is ``jwt``; otherwise the header word
    lowercased when it is ``basic`` or ``bearer``; anything else — a value
    with no space included — is ``other``.
    """
    word, separator, token = credential.partition(" ")
    if not separator:
        return OTHER_SCHEME
    scheme = word.lower()
    if scheme == "bearer":
        if token.startswith(TOKEN_PREFIX):
            return API_KEY_SCHEME
        if len(token.split(".")) == JWT_PARTS:
            return JWT_SCHEME
    return scheme if scheme in HEADER_SCHEMES else OTHER_SCHEME


#: The identity of the temporary administrator of a site without an administrator.

#: Bytes of randomness in the generated password of the temporary administrator.
TEMPORARY_PASSWORD_BYTES = 24

LOCKOUT_MAX_ATTEMPTS = 5
LOCKOUT_BACKOFF_SECONDS = 30.0
CHALLENGE = [(b"www-authenticate", b"Bearer")]

#: A name inside an auth rule: the tag names of ``tags_match``.
RULE_NAME = re.compile(r"[A-Za-z_]\w*")

#: The operators of ``tags_match`` (any case): a tag code that is one of them
#: cannot be named in a rule.
RULE_KEYWORDS = frozenset({"and", "or", "not"})


class AuthApplicationGrammar(ApplicationGrammar):
    """The words the ``_auth`` application adds to a recipe, under its own element."""

    @element(sub_tags="", node_label="store")
    def store(self, store_class: type = None, **params: Any) -> None:
        """The AuthStore: ``store_class`` (``FileAuthStore`` when omitted) and its own kwargs."""

    @element(sub_tags="", node_label="login")
    def login(
        self, max_attempts: int = None, backoff: float = None, password: bool = None
    ) -> None:
        """Password login: lockout ``max_attempts`` and ``backoff`` seconds; ``password=False`` turns it off."""

    @element(sub_tags="provider", collection_key="code", node_label="oidc")
    def oidc(self) -> None:
        """Collection of the external OIDC providers, each labelled by its ``code``."""

    @element(parent_tags="oidc", sub_tags="")
    def provider(
        self,
        code: str,
        issuer: str = None,
        client_id: str = None,
        client_secret: str | BagResolver = None,
        scopes: str = "openid email profile",
    ) -> None:
        """One OIDC provider: ``code`` (required), ``issuer``, ``client_id``,
        optional ``client_secret`` and ``scopes``."""

    @element(sub_tags="", node_label="self_registration")
    def self_registration(self, status: str = None, tags: list = None) -> None:
        """Self registration of a user unknown to the store: birth ``status`` and ``tags``."""


class AuthApplicationBase(RoutedApplication):
    """The authentication application, mounted at ``/_auth`` (see module docstring)."""

    openapi_info: ClassVar[dict[str, Any]] = {
        "title": "kajenn authentication endpoints",
        "version": "1.0.0",
    }
    code = AUTHENTICATION_CODE
    mount = AUTHENTICATION_CODE
    grammar: type = AuthApplicationGrammar

    def __init__(self, **kwargs: Any) -> None:
        self._cache_ttl: float = kwargs.pop("cache_ttl", DEFAULT_CREDENTIAL_CACHE_TTL)
        self._store_options: dict[str, Any] = kwargs.pop("store", {})
        self._login_policy: dict[str, Any] = kwargs.pop("login", {})
        self._oidc_providers: dict[str, dict[str, Any]] = kwargs.pop("oidc", {})
        self._self_registration: dict[str, Any] = {}
        self.self_registration = kwargs.pop("self_registration", {})
        self._store: AuthStore | None = None
        self._sections: dict[str, RoutingClass] = {}
        super().__init__(**kwargs)
        self._auth_method_registry = AuthMethodRegistry(self)
        self.register_auth_method(PasswordMethod(self, "password"))
        for code, provider in self.oidc_providers.items():
            self.register_auth_method(OidcMethod(self, f"oidc:{code}", code, provider))
        self.attach_section(UsersSection(self), name="users")
        self.attach_section(GroupsSection(self), name="groups")
        self.attach_section(TagsSection(self), name="tags")
        self.attach_section(TokensSection(self), name="tokens")

    @RoutedApplication.server.setter
    def server(self, value: Any) -> None:
        """Read the words of the recipe, then take ownership.

        The recipe is read before ownership: an OIDC method it declares joins
        the router while the router has no server to arm its plugins from.
        """
        handler = getattr(value, "config", None)
        if handler is not None:
            self.read_declared_configuration(handler)
        RoutedApplication.server.fset(self, value)

    def read_declared_configuration(self, handler: Any) -> None:
        """Fold the recipe's ``store``, ``login``, ``oidc`` and ``self_registration`` nodes.

        ``handler`` is the configuration handler of the server taking the
        application. Each provider found is added to ``oidc_providers`` and
        registered as an ``OidcMethod``.
        """
        section = f"applications.{self.code}"
        store_node = handler.node(f"{section}.store")
        if store_node is not None:
            self._store_options = handler.open_attrs(store_node)
        if handler.node(f"{section}.login") is not None:
            self._login_policy = handler.closed_attrs(
                f"{section}.login", "max_attempts", "backoff", "password"
            )
        if handler.node(f"{section}.self_registration") is not None:
            self.self_registration = handler.closed_attrs(
                f"{section}.self_registration", "status", "tags"
            )
        oidc_node = handler.node(f"{section}.oidc")
        if oidc_node is None:
            return
        for child in oidc_node.value:
            provider = handler.closed_attrs(
                f"{section}.oidc.{child.label}",
                "issuer",
                "client_id",
                "client_secret",
                "scopes",
            )
            self.oidc_providers[child.label] = provider
            self.register_auth_method(
                OidcMethod(self, f"oidc:{child.label}", child.label, provider)
            )

    # ── store, policy, registry, sections ──────────────────────────────

    @property
    def store(self) -> AuthStore:
        """The AuthStore, built from the ``store`` options on first use."""
        if self._store is None:
            self._store = self.build_store()
        return self._store

    def bind_store_database(self) -> None:
        """Resolve the opt-in binding before a worker can receive its configuration."""
        if self.store_options.get("store_class") is AsqueelAuthStore:
            self._store = self.build_store()
            self.server.config.auth_database_name = self.database_name()

    def build_store(self) -> AuthStore:
        """Bind the Asqueel store or build a storage-backed store (FileAuthStore by default).

        Raises:
            RuntimeError: The owning server has no storage.
        """
        options = dict(self.store_options)
        store_class = options.pop("store_class", None) or FileAuthStore
        if store_class is AsqueelAuthStore:
            if options:
                raise ValueError("Configure the auth database on the server and select it with db_name")
            return AsqueelAuthStore.for_application(self)
        storage = getattr(self.server, "storage", None)
        if storage is None:
            raise RuntimeError(f"application {self.code!r}: the store needs the server storage")
        built: AuthStore = store_class(storage, **options)
        return built

    @property
    def cache_ttl(self) -> float:
        """Seconds the server keeps an answer cached; ``0`` disables the cache."""
        return self._cache_ttl

    @property
    def store_options(self) -> dict[str, Any]:
        """The ``store`` options: ``store_class`` and its kwargs (may be empty)."""
        return self._store_options

    @property
    def login_policy(self) -> dict[str, Any]:
        """The policy from the ``login`` word (may be empty)."""
        return self._login_policy

    @property
    def password_login(self) -> bool:
        """False when the ``login`` word says ``password=False``."""
        return self.login_policy.get("password") is not False

    def accepts_password_of(self, identity: str) -> bool:
        """Whether a password check runs for ``identity``: always, or only ``_temporary_admin``."""
        return self.password_login or identity == TEMPORARY_ADMIN

    @property
    def oidc_providers(self) -> dict[str, dict[str, Any]]:
        """The declared OIDC providers, keyed by code (may be empty)."""
        return self._oidc_providers

    @property
    def self_registration(self) -> dict[str, Any]:
        """The ``self_registration`` setting: ``status`` and ``tags``; empty when absent."""
        return self._self_registration

    @self_registration.setter
    def self_registration(self, setting: dict[str, Any]) -> None:
        """Take the setting. One whose ``status`` is not a user status is not applied.

        The refused setting leaves self registration off and a warning in the log.
        """
        if setting and setting.get("status") not in USER_STATUSES:
            logging.getLogger(__name__).warning(
                "application %s: self_registration not applied, status %r is not one of %s",
                self.code,
                setting.get("status"),
                ", ".join(USER_STATUSES),
            )
            self._self_registration = {}
            return
        self._self_registration = setting

    @property
    def auth_method_registry(self) -> AuthMethodRegistry:
        """The registry of the login methods."""
        return self._auth_method_registry

    def register_auth_method(self, method: AuthMethod) -> None:
        """Register a login method; its routes, if any, live at ``/_auth/<method_id>/``."""
        self.auth_method_registry.register(method)

    @property
    def sections(self) -> dict[str, RoutingClass]:
        """Attached management sections keyed by their mount segment."""
        return self._sections

    def attach_section(self, section: RoutingClass, name: str) -> None:
        """Attach ``section`` under ``name`` (endpoints at ``/_auth/<name>/...``)."""
        self.route.add_branches({"name": name, "instance": section})
        self.sections[name] = section

    # ── verification ───────────────────────────────────────────────────

    def verify_credential(self, credential: str) -> dict[str, Any]:
        """Verify an ``Authorization`` value (``<scheme> <value>``).

        ``Basic`` is checked on the store's users with the lockout rule;
        ``Bearer gak_...`` with ``AuthStore.verify_token``.

        Returns:
            ``{identity, group, tags, data, valid_until}``.

        Raises:
            HTTPUnauthorized: A malformed, unknown or invalid credential.
        """
        scheme, separator, value = credential.partition(" ")
        if not separator:
            raise HTTPUnauthorized("Malformed Authorization header", headers=CHALLENGE)
        if scheme.lower() == "basic":
            return self._verify_basic(value)
        if scheme.lower() == "bearer":
            return self._verify_bearer(value)
        raise HTTPUnauthorized("Invalid or expired credentials", headers=CHALLENGE)

    def _verify_basic(self, value: str) -> dict[str, Any]:
        """The answer for a ``Basic`` value: password check with the lockout rule."""
        try:
            decoded = base64.b64decode(value, validate=True).decode()
        except (binascii.Error, UnicodeDecodeError):
            raise HTTPUnauthorized("Malformed Basic credentials", headers=CHALLENGE) from None
        identity, separator, password = decoded.partition(":")
        if not separator or not identity:
            raise HTTPUnauthorized("Malformed Basic credentials", headers=CHALLENGE)
        user, refusal = self._verify_login(identity, password)
        if user is None:
            raise HTTPUnauthorized(refusal["error"], headers=CHALLENGE)
        return self._avatar_answer(user["identity"], None)

    def _verify_bearer(self, value: str) -> dict[str, Any]:
        """The answer for a ``Bearer`` value: only a valid ``gak_`` token."""
        verified = self.store.verify_token(value)
        if verified is None:
            raise HTTPUnauthorized("Invalid or expired credentials", headers=CHALLENGE)
        return {
            "identity": verified["identity"],
            "group": verified["group"],
            "tags": verified["tags"],
            "data": self.person_data(self.store.get_user(verified["identity"])),
            "valid_until": verified["expires_at"],
        }

    def _avatar_answer(self, identity: str, group: str | None) -> dict[str, Any]:
        """``{identity, group, tags, data, valid_until}`` of a confirmed user in ``group``.

        ``group=None`` means the user's primary group. Raises
        ``HTTPUnauthorized`` for an unknown identity, a status that does not
        authenticate, or a group the user does not belong to.
        """
        user = self.store.get_user(identity)
        if user is None or user.get("status") != AUTHENTICATING_STATUS:
            raise HTTPUnauthorized("Unknown or disabled identity", headers=CHALLENGE)
        try:
            tags = self.store.get_user_tags(identity, group)
        except ValueError as refused:
            raise HTTPUnauthorized(str(refused), headers=CHALLENGE) from None
        return {
            "identity": identity,
            "group": group if group is not None else user.get("primary_group"),
            "tags": tags,
            "data": self.person_data(user),
            "valid_until": None,
        }

    def person_data(self, user: dict[str, Any] | None) -> dict[str, Any]:
        """The person fields of ``user`` (``PERSON_FIELDS``), each ``None`` when unknown.

        This is the ``data`` of every avatar answer: the user record is the
        source of truth, whatever the way of entering. No record: ``{}``.
        """
        if user is None:
            return {}
        return {field: user.get(field) for field in PERSON_FIELDS}

    def _verify_login(
        self, identity: str, password: str
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """Check a password under the lockout rule: ``(user, {})`` or ``(None, refusal)``.

        The refusal is the ``{"error": ...}`` shape, with ``remaining_attempts``
        when the identity has a record. A refused attempt during a lockout
        leaves the counter as it is; a failure counts; a success resets. With
        the password login off (``accepts_password_of``) the check does not
        run and the counter is not touched.
        """
        if not self.accepts_password_of(identity):
            return None, {"error": "Password login is disabled"}
        record = self.store.get_user(identity)
        failures = self.store.get_login_failures(identity)
        if (
            record is not None
            and failures is not None
            and self._lock_seconds_remaining(failures) > 0
        ):
            return None, {"error": "Too many failed attempts"}
        verified = self.store.verify_password(identity, password)
        if verified is None:
            if record is None:
                return None, {"error": "Invalid credentials"}
            if failures is None:
                failures = {"identity": identity, "failed_attempts": 0}
            failures["failed_attempts"] += 1
            failures["last_failed_at"] = time.time()
            self.store.save_login_failures(failures)
            max_attempts = self.login_policy.get("max_attempts", LOCKOUT_MAX_ATTEMPTS)
            remaining = max(0, max_attempts - failures["failed_attempts"])
            return None, {"error": "Invalid credentials", "remaining_attempts": remaining}
        if failures is not None:
            self.store.delete_login_failures(identity)
        return verified, {}

    def _lock_seconds_remaining(self, record: dict[str, Any]) -> float:
        """Seconds left in ``record``'s lockout window, ``0.0`` when not locked."""
        policy = self.login_policy
        failed = record.get("failed_attempts", 0)
        max_attempts = policy.get("max_attempts", LOCKOUT_MAX_ATTEMPTS)
        if failed < max_attempts:
            return 0.0
        backoff = policy.get("backoff", LOCKOUT_BACKOFF_SECONDS)
        window = backoff * 2 ** (failed - max_attempts)
        remaining: float = max(0.0, record.get("last_failed_at", 0.0) + window - time.time())
        return remaining

    # ── declared tags and system users ─────────────────────────────────

    @property
    def declared_tags(self) -> list[dict[str, Any]]:
        """``AUTH_ADMIN``, the tag the management sections ask for."""
        return [{"code": ADMIN_TAG, "description": "Management of users, groups, tags and tokens"}]

    def on_startup(self) -> None:
        """Create the declared records, then the temporary administrator; watch for added apps.

        Every application the server holds is read with
        ``create_declared_records``; then ``refresh_temporary_admin``. An
        application written later in the ``applications`` branch of the live
        configuration is read once the server has registered it.
        """
        for app in list(self.server.applications.values()):
            self.create_declared_records(app)
        self.refresh_temporary_admin()
        self.server.application_nodes.subscribe(self.code, insert=self._application_written)

    # ── temporary administrator ────────────────────────────────────────

    @property
    def has_admin(self) -> bool:
        """True when a user other than ``_temporary_admin`` is an administrator.

        An administrator has status ``confirmed``, ``system`` false, and
        ``AUTH_ADMIN`` among its own tags or the tags of any of its groups.
        """
        for user in self.store.user_list:
            if user["identity"] == TEMPORARY_ADMIN:
                continue
            if user.get("status") != AUTHENTICATING_STATUS or user.get("system", False):
                continue
            if ADMIN_TAG in user.get("tags", []):
                return True
            for code in user.get("groups", []):
                group = self.store.get_group(code)
                if group is not None and ADMIN_TAG in group.get("tags", []):
                    return True
        return False

    def refresh_temporary_admin(self) -> None:
        """Write ``_temporary_admin`` with a new password when the site has no administrator.

        The password is logged once, in one warning line with the identity.
        The tokens issued to ``_temporary_admin`` before are deleted: nothing
        obtained with an earlier password stays valid.
        With an administrator the record of ``_temporary_admin`` is deleted
        and nothing is logged. A store that cannot be built or written
        (``RuntimeError``, ``StorageError``) writes nothing and a warning is
        logged.
        """
        try:
            self._write_temporary_admin()
        except (RuntimeError, StorageError) as failure:
            logging.getLogger(__name__).warning(
                "application %s: temporary administrator not written: %s", self.code, failure
            )

    def _write_temporary_admin(self) -> None:
        """The writes of ``refresh_temporary_admin``; a store failure propagates."""
        if self.has_admin:
            self.store.delete_user(TEMPORARY_ADMIN)
            return
        for token in self.store.token_list:
            if token.get("user") == TEMPORARY_ADMIN:
                self.store.delete_token(token["key_id"])
        password = secrets.token_urlsafe(TEMPORARY_PASSWORD_BYTES)
        self.store.save_user(
            {
                "identity": TEMPORARY_ADMIN,
                "groups": [],
                "primary_group": None,
                "tags": [ADMIN_TAG],
                "status": AUTHENTICATING_STATUS,
                "system": False,
                "email": None,
                "external_ids": [],
                "password_hash": self.store.hash_password(password),
            }
        )
        self.store.delete_login_failures(TEMPORARY_ADMIN)
        logging.getLogger(__name__).warning(
            "application %s: temporary administrator %s, password %s",
            self.code,
            TEMPORARY_ADMIN,
            password,
        )

    async def remove_temporary_admin(self) -> None:
        """Delete ``_temporary_admin`` when another administrator exists (see ``has_admin``).

        After the deletion the credential cache of the server and of every
        joined process is emptied: the password, the sessions and the tokens
        of ``_temporary_admin`` stop working at once. Nothing happens when the
        record does not exist or no other administrator exists.
        """
        if self.store.get_user(TEMPORARY_ADMIN) is None or not self.has_admin:
            return
        self.store.delete_user(TEMPORARY_ADMIN)
        await self.server.forget_credentials_everywhere()

    def on_remove(self) -> None:
        """Stop watching the ``applications`` branch of the live configuration."""
        self.server.application_nodes.unsubscribe(self.code, any=True)

    def _application_written(self, node: Any, pathlist: Any = (), **_: Any) -> None:
        """Read the application of a node written at runtime, after the server registered it.

        A node written inside an application (``pathlist`` not empty) is none.
        """
        if pathlist:
            return
        code = node.attr.get("code") or node.label
        asyncio.get_running_loop().call_soon(self._read_added_application, code)

    def _read_added_application(self, code: str) -> None:
        """``create_declared_records`` on the application ``code``, when the server holds it."""
        app = self.server.applications.get(code)
        if app is not None:
            self.create_declared_records(app)

    def create_declared_records(self, app: Any) -> None:
        """Write the missing records of the tags and system users ``app`` declares.

        A tag is written as ``{code, description, owner, reserved, parent}``:
        ``code`` and ``parent`` as declared, ``owner`` the code of ``app``,
        missing fields from ``NEW_TAG_DEFAULTS``. A system user is written as
        declared, with ``system`` true and no token. A record that already
        exists is left as it is; a tag record that exists with another
        ``owner`` is also reported with a warning, since two applications then
        share one tag.

        Nothing stops the boot or the ``joined`` call: an entry whose
        ``code``, ``parent``, ``identity`` or ``tags`` has the wrong type, a
        tag whose ``code`` is not a name an auth rule can hold (an operator, or
        a character outside letters, digits and ``_``), and a user record the
        store refuses, are not written and a warning is logged; a store that
        cannot be built or written (``RuntimeError``, ``StorageError``) writes
        nothing for ``app`` and a warning is logged, and the first request
        that uses the store gets the error.
        """
        try:
            self._write_declared_records(app)
        except (RuntimeError, StorageError) as failure:
            self._warn_declaration(app, "declared records not written", failure)

    def _warn_declaration(self, app: Any, what: str, reason: Any) -> None:
        """Log a warning about a declaration of ``app`` that was not written."""
        logging.getLogger(__name__).warning(
            "application %s: %s of %r: %s", self.code, what, app.code, reason
        )

    def _write_declared_records(self, app: Any) -> None:
        """The writes of ``create_declared_records``; a store failure propagates."""
        store = self.store
        for tag in app.declared_tags:
            parent = tag.get("parent", NEW_TAG_DEFAULTS["parent"])
            if not isinstance(tag.get("code"), str) or not isinstance(parent, (str, type(None))):
                self._warn_declaration(app, "tag not written", f"bad code or parent in {tag!r}")
                continue
            if not RULE_NAME.fullmatch(tag["code"]) or tag["code"].lower() in RULE_KEYWORDS:
                self._warn_declaration(
                    app, "tag not written", f"a rule cannot hold the code {tag['code']!r}"
                )
                continue
            code = tag["code"]
            existing = store.get_tag(code)
            if existing is not None:
                if existing.get("owner") != app.code:
                    self._warn_declaration(
                        app,
                        "tag not written",
                        f"{code!r} already exists with owner {existing.get('owner')!r}",
                    )
                continue
            store.save_tag(
                {
                    **NEW_TAG_DEFAULTS,
                    "description": tag.get("description", NEW_TAG_DEFAULTS["description"]),
                    "reserved": tag.get("reserved", NEW_TAG_DEFAULTS["reserved"]),
                    "code": code,
                    "owner": app.code,
                    "parent": parent,
                }
            )
        for user in app.system_users:
            tags = user.get("tags", [])
            if not isinstance(user.get("identity"), str) or not (
                isinstance(tags, list) and all(isinstance(tag, str) for tag in tags)
            ):
                self._warn_declaration(
                    app, "system user not written", f"bad identity or tags in {user!r}"
                )
                continue
            if store.get_user(user["identity"]) is not None:
                continue
            record = {**user, "tags": tags, "system": True}
            try:
                store.save_user(record)
            except ValueError as refused:
                self._warn_declaration(
                    app, f"system user {user['identity']!r} not written", refused
                )

    def get_tags_refusal(self, body: dict[str, Any]) -> dict[str, Any]:
        """The ``{"error": ...}`` answer for a ``tags`` field the management refuses.

        Refused: a ``tags`` value that is not a list of strings, and a name
        that is not the code of a tag record. Empty when ``body`` has no
        ``tags`` field or every name is the code of a tag record.
        """
        tags = body.get("tags", [])
        if not (isinstance(tags, list) and all(isinstance(tag, str) for tag in tags)):
            return {"error": "tags must be a list of tag codes"}
        known = {record["code"] for record in self.store.tag_list}
        unknown = [tag for tag in tags if tag not in known]
        if not unknown:
            return {}
        return {"error": f"Unknown tags: {', '.join(unknown)}"}

    def get_groups_refusal(self, body: dict[str, Any]) -> dict[str, Any]:
        """The ``{"error": ...}`` answer for a ``groups`` field the management refuses.

        Refused: a ``groups`` value that is not a list of strings, and a code
        that is not the code of a group record. Empty when ``body`` has no
        ``groups`` field or every code is the code of a group record.
        """
        groups = body.get("groups", [])
        if not (isinstance(groups, list) and all(isinstance(code, str) for code in groups)):
            return {"error": "groups must be a list of group codes"}
        unknown = [code for code in groups if self.store.get_group(code) is None]
        if not unknown:
            return {}
        return {"error": f"Unknown groups: {', '.join(unknown)}"}

    def _bus_only(self, request: Any) -> None:
        """Refuse a caller that did not come through the KajennBus (403)."""
        if request is None or not request.scope.get("kajenn.kbus"):
            raise HTTPForbidden("this route serves the KajennBus only")

    # ── routes called by the server, bus only ──────────────────────────

    @route(media_type="application/json", openapi_method="post")
    def authenticate(
        self, credential: str = "", channel: str = "", _request=None
    ) -> dict[str, Any]:
        """Verify ``credential`` with ``verify_credential``. Bus only.

        Each verification is counted in ``server.event_metrics`` by credential
        scheme, ``accepted`` or ``refused``; a caller refused by the bus gate is not.

        Note:
            Route: POST /_auth/authenticate
        """
        self._bus_only(_request)
        metrics = self.server.event_metrics
        try:
            answer = self.verify_credential(credential)
        except HTTPUnauthorized:
            metrics.record_credential_check(credential_scheme(credential), "refused")
            raise
        metrics.record_credential_check(credential_scheme(credential), "accepted")
        return answer

    @route(media_type="application/json", openapi_method="post")
    async def forget_credential(self, credential: str = "", _request=None) -> dict[str, Any]:
        """Drop the cached avatars of ``credential`` everywhere. Bus only.

        Note:
            Route: POST /_auth/forget_credential
        """
        self._bus_only(_request)
        await self.server.forget_credentials_everywhere(credential)
        return {"status": "ok"}

    @route(media_type="application/json", openapi_method="post")
    def avatar(self, identity: str = "", group: str = "", _request=None) -> dict[str, Any]:
        """The avatar answer of ``identity`` in ``group`` (empty: primary group). Bus only.

        Note:
            Route: POST /_auth/avatar
        """
        self._bus_only(_request)
        return self._avatar_answer(identity, group or None)

    # ── routes called by a client ──────────────────────────────────────

    @route(media_type="application/json", openapi_method="post")
    async def login(
        self,
        identity: str = "",
        password: str = "",
        group: str = "",
        check_only: bool = False,
        _request=None,
    ) -> dict[str, Any]:
        """Verify the password; attach the avatar, or with ``check_only`` start a pending login.

        Every answer is counted in ``server.event_metrics`` as scheme ``password``:
        ``refused`` when it has an ``error`` key, otherwise ``accepted``. Any
        pending login of the session is deleted first (``interactive_login``).

        Note:
            Route: POST /_auth/login
        """
        session = self.login_session(_request)
        PendingLogin(session).clear()
        answer = await self._login(identity, password, group, check_only, session)
        outcome = "refused" if "error" in answer else "accepted"
        self.server.event_metrics.record_credential_check("password", outcome)
        return answer

    async def _login(
        self, identity: str, password: str, group: str, check_only: bool, session: Any
    ) -> dict[str, Any]:
        """Verify the password, then attach the avatar or start the pending login."""
        if not identity or not password:
            return {"error": "Identity and password are required"}
        verified: tuple[dict[str, Any] | None, dict[str, Any]] = await self.server.run_sync(
            self._verify_login, identity, password
        )
        user, refusal = verified
        if user is None:
            return refusal
        if check_only:
            challenge, seconds = PendingLogin(session).start(user)
            return {
                "challenge": challenge,
                "groups": self.login_groups(user),
                "primary_group": user.get("primary_group"),
                "expires_in": seconds,
            }
        active_group = group or None
        try:
            tags = self.store.get_user_tags(identity, active_group)
        except ValueError as refused:
            return {"error": str(refused)}
        if active_group is None:
            active_group = user.get("primary_group")
        avatar = Avatar(identity, tags, group=active_group)
        session.attach_avatar(avatar)
        return {
            "identity": avatar.identity,
            "group": avatar.group,
            "tags": avatar.tags,
            "groups": list(user.get("groups", [])),
        }

    def login_groups(self, user: dict[str, Any]) -> list[str]:
        """The groups of ``user`` that have a group record, in the order of the user record."""
        return [code for code in user.get("groups", []) if self.store.get_group(code) is not None]

    def login_session(self, request: Any) -> Any:
        """The session of a login request, with ``Cache-Control: no-store`` on the answer.

        Raises:
            HTTPForbidden: The request has no session (the session middleware is off).
        """
        session = request.session if request is not None else None
        if session is None:
            raise HTTPForbidden("the login needs a session")
        request.response.set_header("Cache-Control", "no-store")
        return session

    @route(media_type="application/json", openapi_method="post")
    async def confirm_login(
        self, challenge: str = "", group: str = "", _request=None
    ) -> dict[str, Any]:
        """Consume the pending login of ``challenge`` and attach the avatar (``interactive_login``).

        No ``await`` runs between reading the pending login and attaching the
        avatar: two confirmations of one challenge give at most one sign-in.

        Note:
            Route: POST /_auth/confirm_login
        """
        session = self.login_session(_request)
        pending = PendingLogin(session)
        record = pending.matching(challenge)
        if record is None:
            return {"error": "Sign in again"}
        user = self.store.get_user(record["identity"])
        if (
            user is None
            or not pending.is_current(record, user)
            or user.get("status") != AUTHENTICATING_STATUS
            or user.get("system", False)
        ):
            pending.clear()
            return {"error": "Sign in again"}
        groups = self.login_groups(user)
        if not group and len(groups) > 1:
            return {"error": "Select a group", "groups": groups}
        pending.clear()
        if not group and len(groups) == 1:
            group = groups[0]
        if group and group not in groups:
            return {"error": "Sign in again"}
        tags = self.store.get_user_tags(user["identity"], group or None)
        avatar = Avatar(user["identity"], tags, group=group or None)
        session.attach_avatar(avatar)
        return {
            "identity": avatar.identity,
            "group": avatar.group,
            "tags": avatar.tags,
            "groups": groups,
        }

    @route(media_type="application/json", openapi_method="post")
    def cancel_login(self, challenge: str = "", _request=None) -> dict[str, Any]:
        """Delete the pending login of ``challenge``; another challenge changes nothing.

        Note:
            Route: POST /_auth/cancel_login
        """
        session = self.login_session(_request)
        pending = PendingLogin(session)
        cancelled = pending.matching(challenge) is not None
        if cancelled:
            pending.clear()
        return {"cancelled": cancelled}

    @route(media_type="application/json", openapi_method="post")
    def logout(self, _request=None) -> dict[str, Any]:
        """Delete the session of the request; no error when there is none.

        Only the session the request cookie names can be closed: the session id
        is not a credential, so a caller never names a session (kajenn#170).

        Note:
            Route: POST /_auth/logout
        """
        session = _request.session if _request is not None else None
        if session is not None:
            _request.response.set_header("Cache-Control", "no-store")
            self.server.session_store.delete(session.id)
        return {"status": "ok"}

    @route(media_type="application/json")
    def session_state(self, _request=None) -> dict[str, Any]:
        """The identity and active group of the request's session: ``{identity, group}``.

        Both are None for an anonymous session. A client reads it after a lost
        answer, before it offers another sign-in.

        Note:
            Route: GET /_auth/session_state
        """
        root = _request.session.avatar() if _request is not None and _request.session else None
        if _request is not None:
            _request.response.set_header("Cache-Control", "no-store")
        return {
            "identity": root.identity if root is not None else None,
            "group": root.group if root is not None else None,
        }

    async def execute(self, request: Request) -> Any:
        """Refuse a browser request from another origin (``cross_origin_refusal``), then execute.

        Raises:
            HTTPForbidden: The origin rule refuses the request; no handler runs.
        """
        refusal = cross_origin_refusal(
            request.scope, getattr(self.server, "external_url", None), self.http_channel
        )
        if refusal is not None:
            raise HTTPForbidden(f"cross-origin request refused: {refusal}")
        return await super().execute(request)

    @route(media_type="application/json")
    def login_methods(self) -> dict[str, Any]:
        """Public descriptors of the registered login methods.

        Note:
            Route: GET /_auth/login_methods
        """
        methods = self.auth_method_registry.descriptor_list
        if not self.password_login and self.store.get_user(TEMPORARY_ADMIN) is None:
            methods = [method for method in methods if method["kind"] != "form"]
        return {"methods": methods}
