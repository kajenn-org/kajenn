# Authentication pages

The authentication pages are the browser pages of `_auth`. They give a login
page for every user and an administration page for users, groups, tags and
API tokens. They are optional. The JSON routes of `_auth` work without them
(see [Authentication](authentication.md)).

## Prerequisites

- A site that declares `_auth` (see [Authentication](authentication.md)).
- The `auth-ui` extra. It installs `gramlot` and `gramlot-py-server` 0.6.0
  or later:

```bash
pip install "kajenn[auth-ui]"
```

The core of Kajenn does not import Gramlot. Only `kajenn.auth_app.ui` needs it.

## Enable the pages

Declare `GramlotAuthApplication` with the code `_auth`, in place of
`AuthApplicationBase`:

```python
from kajenn.auth_app.ui import GramlotAuthApplication

apps.application(code="_auth", app_class=GramlotAuthApplication)
```

`GramlotAuthApplication` is a subclass of `AuthApplicationBase`. Every route,
store option and login policy stays the same. All the settings of
`AuthApplicationBase` apply: `store`, `login`, `oidc`, `self_registration`,
`cache_ttl`.

The application adds three settings for the login page. Each part is absent
when its setting is not given:

| Setting | Effect |
|---|---|
| `login_icon` | The URL of an image above the login form. |
| `forgot_password_url` | The URL of a "Forgot password?" link. |
| `register_url` | The URL of a "Register" link. |

```python
apps.application(
    code="_auth",
    app_class=GramlotAuthApplication,
    login_icon="/static/brand.svg",
    register_url="/join",
)
```

Kajenn does not supply the pages of the two links.

## The pages

| URL | Who can open it | Content |
|---|---|---|
| `/_auth/ui/login` | everyone | The login page. |
| `/_auth/ui/` | `AUTH_ADMIN` | The administration page. |

## The login page

The page shows a form with **Username** and **Password**, and one button for
each OIDC provider of `_auth`.

To sign in with a password:

1. Type the username and the password.
2. Click **Sign in**.
3. If the user has more than one group, select the **Active group**.
4. Click **Sign in** again.

Step 2 calls `login` with `check_only`: the server checks the password and
attaches nothing. Step 4 calls `confirm_login` with the selected group. The
server attaches the avatar to the session only then. A user with one group
or no group skips steps 3 and 4.

**Cancel** deletes the pending login. The session stays anonymous.

After a login, the page shows the user and the active group, and a
**Sign out** button. **Sign out** deletes the session of the browser: every
application of the server is signed out. A session at an external provider
stays open.

The page opens the `next` query parameter after a login, when it is a local
path. With `?embedded=1` the page runs in the frame that a protected Gramlot
page opens (see [The login dialog of a protected Gramlot page](#the-login-dialog-of-a-protected-gramlot-page)).

The lockout policy of `login(max_attempts, backoff)` applies to every
password check.

### Turn the password login off

To accept only the OIDC providers, turn the password login off:

```python
auth_app.login(password=False)
```

The login page then shows only the provider buttons, **Cancel** and the
"Register" link. The username, the password, **Sign in** and the "Forgot
password?" link are absent. They stay while `_temporary_admin` exists,
because that user signs in only with a password.

Before you turn the password login off, make sure that an administrator can
sign in with a provider. `gak_` tokens keep working.

## Sign in with Google

Google is an OIDC provider. `_auth` speaks OIDC to it directly: no Keycloak
and no other intermediate service is necessary.

1. In the Google Cloud console, create an OAuth client of type
   **Web application**.
2. Add this authorized redirect URI: `<external_url>/_auth/oidc:google/callback`.
3. Set `external_url` on the server. Without it the OIDC routes are not
   available, and the login page shows no provider button.
4. Declare the provider on `_auth`:

```python
from genro_bag.resolvers import EnvResolver

auth_app.oidc().provider(
    code="google",
    issuer="https://accounts.google.com",
    client_id="<client id>.apps.googleusercontent.com",
    client_secret=EnvResolver("GOOGLE_CLIENT_SECRET"),
)
```

The login page now shows the button **Sign in with google**. The Google page
opens in the whole window. After the login, the browser returns to the page
that asked for it.

`_auth` finds the user by the Google account, then by the verified email.
To let people that the store does not have sign in, declare
`self_registration`:

```python
auth_app.self_registration(status="waiting", tags=["GUEST"])
```

With status `waiting`, an administrator must set the status `confirmed` on
the **Users** tab before the user can sign in. The complete rules are in
[OIDC](authentication.md#oidc).

```{admonition} In revisione
:class: warning

The Google login needs a Kajenn release later than 0.10.3. Up to 0.10.3 the
callback answers 400, because it refuses the parameters that Google adds to
the URL. The login is checked against a fake provider, not yet with a real
Google account.
```

## The administration page

The page has four tabs: **Users**, **Groups**, **Tags** and **API tokens**.
The top bar shows the signed-in user, the active group and **Sign out**.

Each tab has a list with a search field. To change a record:

1. Double-click the row of the record. A dialog opens with the form.
2. Change the fields.
3. Click **Save**. The dialog closes.

To create a record, click **New** (on **API tokens**: **Issue token**) and
fill the empty form.

A refused save keeps the form and shows the error. Every delete asks for a
confirmation that names its consequence. The page calls the management
routes of `_auth`: the same rules and the same refusals apply, and every
write empties the credential cache.

### Users

| Field | Meaning |
|---|---|
| Username | The identity. You cannot change it after the creation. |
| Email | The email of the user. An OIDC login can find the user by this email. |
| Status | `Confirmed` can sign in. `Waiting` cannot sign in yet. `Banned` cannot sign in. |
| Groups | The groups of the user. |
| Primary group | The active group when the login does not select one. |
| Personal tags | The tags of the user, apart from the tags of its groups. |
| Tags through the primary group | Read only: the tags of the user with its primary group active. |
| Password, Confirm password | Only for a new user. Empty: the user has no password. |

Commands of an existing user:

- **Save** — writes the fields.
- **Set password** — sets a new password.
- **Delete** — deletes the user. Its API tokens are deleted too and its
  sessions end. You cannot delete the user that you are signed in with.

### Groups

| Field | Meaning |
|---|---|
| Code | The code of the group. You cannot change it after the creation. |
| Description | Free text. |
| Tags | The tags that the members get when the group is active. |
| Members | The users of the group. A user removed from its primary group loses its primary group. |

**Delete** refuses a group that has members.

### Tags

| Field | Meaning |
|---|---|
| Code | Letters, digits and `_`. It starts with a letter or `_`. It is not `and`, `or` or `not`. |
| Description | Free text. |
| Parent | Another tag. The tree only arranges the tags: a parent tag does not give its children. |
| Assigned to | Read only: the users, groups and tokens that hold the tag. |

The list also shows **Declared by**: the application that declared the tag.
**Delete** is available only for a tag that nobody holds and that no
application declared.

### API tokens

| Field | Meaning |
|---|---|
| User | The user that owns the token. |
| Every tag of the user | The token gets the personal tags of the user and the tags of its primary group, read again at each request. |
| Tags | The token gets only these tags, and only while the user holds them. |
| Expires | `YYYY-MM-DD HH:MM`, local time. Empty: the token does not expire. |
| State | Read only: `active`, `revoked` or `expired`. |

After **Issue**, the dialog shows the key. Copy it at once: the page shows
it one time only. A token cannot be changed after the issue.

- **Revoke** — the token stops working at once. The record stays in the
  list with the state `revoked`.
- **Delete** — the token stops working at once and its record is deleted.

## The first administrator

1. Start the site with an empty store.
2. Read the password of `_temporary_admin` in the server log.
3. Open `/_auth/ui/` and sign in as `_temporary_admin`.
4. Create a user with status `confirmed`, a password and `AUTH_ADMIN` (as a
   personal tag or through a group).

The page refuses this first administrator without a password or with another
status: nobody could sign in after the removal of `_temporary_admin`. The
save removes `_temporary_admin`, so its session ends and the page shows the
login again.

## The login dialog of a protected Gramlot page

With `GramlotAuthApplication` at `_auth`, every Gramlot application of the
server (`gramlot_py_server.kajenn.Application`) adds a server adapter to its
pages. The adapter changes the browser behaviour of a page whose `main` call
fails:

- `not_authenticated` — the page build stops and the adapter opens
  `/_auth/ui/login` in a dialog over the page. After the login, the adapter
  sends the `main` call again and the build continues, without a new load of
  the page. Cancel closes the dialog and shows a Sign in command.
- `not_authorized` — the adapter shows "Access denied" and a Sign out command.

The adapter does not change other calls. An endpoint or a source answers its
error envelope (`not_authenticated`, `not_authorized`) as before, never HTML.
The adapter repeats only the `main` call: a refused write stays refused.

The rule of a page is `Page.pageAuthTags()`. An `@endpoint(auth=...)` or a
`@source(auth=...)` rule replaces it for that method. The rules read the tags
of the avatar: the personal tags and the tags of the active group only.

A WebSocket channel of a page reads the session at each call. A logout, a
deleted user or a changed tag applies to the next call on an open socket.
