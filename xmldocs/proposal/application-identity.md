<!-- generated from application-identity.xml by xmldocs: do not edit, edit the XML -->

## Identity, avatar and tags of the applications
*Proposal · proposal/application-identity · 2026-12-25 · draft*

### Problem

One server holds more than one application. The users and the tags are the same for all of them. The applications do not have their own view of a person.

This document keeps the rules that the owner gave on 2026-12-25. The design is still to be made.

### Current state

- `READ` `src/kajenn/spa_transport.py:49` · 2026-12-25 — `SpaApplicationBase` has no cookie of its own. It keeps the connection id in the session of the server.
- `READ` `src/kajenn/routed_application.py:497` · 2026-12-25 — `server.authenticate(scope)` does not receive the application. The avatar has all the tags of the user.
- `READ` `src/kajenn/auth/mixin.py:239` · 2026-12-25 — The avatar of a session request is written on the one root slot of the session.
- `READ` `src/kajenn/wsx.py:273` · 2026-12-25 — A WSX socket gets its avatar when it opens, before the application of each message is known.
- `READ` `src/kajenn/auth_app/auth_app.py:753` · 2026-12-25 — A tag record has an `owner`, the application that declared it. The code of a tag is unique in the store.
- `READ` `src/kajenn/auth_app/auth_app.py:614` · 2026-12-25 — `_auth` reads `self.server.applications` at startup and subscribes to `self.server.application_nodes`.
- `READ` `src/kajenn/auth_app/auth_app.py:323` · 2026-12-25 — The management is in four sections: `users`, `groups`, `tags` and `tokens`. They write directly to the store of `_auth`.

### Proposed solution

#### Rules given by the owner (2026-12-25)

- The session and its cookie belong to the server. A SPA application looks only at its own connection cookie, and it holds the register of users, connections and pages.
- A person proves the identity one time. After that, every application knows who the person is.
- An application accepts a person who has tags of that application. If necessary, it asks only for its additional login data, for example the site or the office.
- There is one avatar for each application.
- The management of users and tags is for the SPA applications. The other applications can have tokens.
- With Keycloak, each application is a separate client.
- `_auth` needs a review. The authentication can stay in the server. The part with the GUI, which manages the users and the tags, could be detached.

#### Proposed, not decided

- The session of the server keeps only the identity. The avatar of a person is in the connection of the SPA application.
- The request to `_auth` for the tags names the application, and the answer has only the tags of that application.
- A command from one application to another carries the identity. The avatar for the destination is built there.
- The register of the pages stays in the SPA application. The server has no index of the pages.

### Decisions

- **d-no-tags** `open` — A known person opens an application and has no tags of that application. What does the person find?
   1. **The person enters as a guest**: The application shows only its public part. It knows the person and can offer a request for access.
   2. **The person is refused**: The person sees less than an unknown visitor, who can open the public pages.

### Related documents

- `proposal/remote-application-process` — The light process of a remote application
