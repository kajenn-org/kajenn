<!-- generated from remote-application-process.xml by xmldocs: do not edit, edit the XML -->

## The light process of a remote application
*Proposal · proposal/remote-application-process · 2026-12-25 · draft*

### Problem

An application with `spawner="subprocess"` runs in its own process. That process creates a complete `AsgiServer` for one application ([kajenn-org/kajenn#198](https://github.com/kajenn-org/kajenn/issues/198)).

The process must be as light as possible. It must contain only the application and what the application needs to work through kbus.

An application can also need a container image different from the image of the server. The process must be correct for that case from the start (owner, 2026-12-25). If not, the solution must change immediately after.

#### The original design (owner)

1. An application is a routing class. kajenn mounts it and it runs in the process of kajenn.
2. A remote application runs in a separate process. kbus makes this transparent.
3. The process of the remote application contains the minimum to manage the application and the kbus that talks to the server.

The code of today follows points 1 and 2. It does not follow point 3.

### Current state

#### How the process starts

- `READ` `src/kajenn/spawner.py:116` · 2026-12-25 — The spawner starts `python -m kajenn serve <config> --role application:<code>` with the Python of the server.
- `READ` `src/kajenn/asgi_server.py:155` · 2026-12-25 — The process builds an `AsgiServer` from the complete configuration, then keeps only the application with that code.
- `RUN` `src/kajenn/config/default_config.py:119` · 2026-12-25 — The process executes the whole `config.py`. Thus it also imports the modules of the other applications.
- `RUN` `src/kajenn/__init__.py:31` · 2026-12-25 — An import of any `kajenn` module executes `kajenn/__init__.py`, which imports the complete package.
- `READ` `src/kajenn/kbus_mixin.py:780` · 2026-12-25 — The process calls `demux` on a request that the main process already gave to the application. It does the same at lines 667 and 717 for WSK and websocket.

#### What ties the process to the machine of the server

- `READ` `src/kajenn/spawner.py:215` · 2026-12-25 — `SPAWNERS` has one entry, `subprocess`: a child process in the same container. Thus the application uses the image of the server. The recipe has no word for an image.
- `READ` `src/kajenn/spawner.py:117` · 2026-12-25 — The process reads `config.py` from the disk of the server.
- `READ` `src/kajenn/spawner.py:118` · 2026-12-25 — The process inherits all the environment variables of the server.
- `READ` `src/kajenn/config/elements.py:325` · 2026-12-25 — The recipe holds the imported class. Thus the server must have the code of the application.
- `READ` `src/kajenn/remote_application.py:182` · 2026-12-25 — The mount in the server reads from the class: `code`, `mount`, the broadcast hooks, `serve_websocket`, `uses_session_websocket` and `uses_spa_visits`. The recipe reads its grammar.
- `READ` `src/kajenn/kbus_mixin.py:381` · 2026-12-25 — The server recognizes a process by its pid. Two containers can have the same pid.
- `READ` `src/kajenn/kbus_mixin.py:316` · 2026-12-25 — The URL for the process uses the address where the server listens. An address such as `0.0.0.0` is not an address that a different container can call.
- `RUN` `genro_bag Bag.to_tytx` · 2026-12-25 — An `EnvResolver` travels as a resolver: the process that receives it reads its own environment. A class does not travel (`TypeError`).

#### Where the memory goes

Method: `phys_footprint` on macOS 27.0.1 arm64, Python 3.13.9, median of 5 to 7 runs. No measurement was made on Linux or with a genropy site.

*Memory in MiB*

| Case | MiB |
|---|---|
| Process of a minimal remote application, ready | 57.4 |
| Only the import of `kajenn.__main__` | 57.3 |
| Import of the parts in this proposal and a `kajenn.config` without `server_app` and `genro_storage` | 47.0 |
| Import of the parts in this proposal, without `kajenn.config` | 42.2 |
| Import of `RoutedApplication` alone | 38.4 |
| Import of `kbus` alone | 21.9 |
| Python alone | 7.9 |

*Memory of some libraries in the import of kajenn, in MiB*

| Library | MiB |
|---|---|
| `httpx`, `jwt` and `cryptography` | 8.5 |
| `genro_storage` | 3.8 |
| `uvicorn` | 2.9 |
| `prometheus_client` | 2.7 |
| `psutil` | 2.3 |

The cost is in the imports. A smaller server object saves no memory if the imports do not change.

### Proposed solution

#### Rules given by the owner (2026-12-25)

- **must** — An application in a remote process has the same information and the same behaviour as in process.
- **must** — The parent of the application in the remote process is a fake parent. It is a fake kajenn, not a kajenn.
- **must** — The remote process receives the configuration of the server and only the branch of its application. The application `alfa` receives `applications.alfa`.
- **must-not** — An application does not take another application. It sends a command through a route, and the command goes through kajenn: `alfa`, then kajenn, then `beta`.
- **must-not** — The session of the server does not travel to the remote process.

The next sections are a proposal. The owner did not decide them.

#### What the process contains

1. The application.
2. One kbus member. It receives a request, gives it directly to the application and sends the answer. It does not call `demux`. When the application calls its own route with `kbus_call`, the fake parent removes the mount from the path.
3. The fake parent, the object that the application reads as `self.server`.

*Answers of the fake parent*

| It answers alone | It asks the server over kbus |
|---|---|
| `config` | `authenticate` |
| `databases`, `take_database`, `release_databases` | `kbus_call`, `kbus_post` to other applications |
| `run_sync`, `run_on_loop` | `send_message` and `forward_spa_message` to a page |
| `requests` of the application | `applications_broadcast` |
| `external_url`, `debug`, route plugins, process metrics | `application_failed` |

`storage` loads on first use. The register of a SPA application stays in the application, in this process.

#### What the process does not contain

*Left out*

| Part | Where it stays |
|---|---|
| `uvicorn` and the HTTP port | Main process |
| The middleware and the session store | Main process |
| `_server`, `_auth` and the OIDC libraries | Main process |
| The sockets of the pages | Main process |
| The selection of the application and the start of the processes | Main process |
| The other applications and their configuration | Main process or their own process |
| The tasks | Not in this proposal: their management needs a complete review, which comes last (owner, 2026-12-25) |

#### One contract for the same image and for a different image

- **must** — The process starts with only two things: the kbus URL with its credential and connection options, and an image that contains the application. It uses no file, no environment variable and no pid of the server. *(The process is then the same in a child process and in a container)*

*What changes from today*

| Subject | Today | Proposed |
|---|---|---|
| Configuration | Read from `config.py` | Received from the server |
| Class | Imported by the server and by the process | Sent as text, `module:Class`. Only the process imports it. |
| Data that the server reads from the class | Read on the class | Sent by the process with `server.joined`, with the well-known paths and the tags |
| Name of one start of the process | The pid | A value that the server creates for each start |
| Version | Always the same | Sent at the connection. The server refuses a protocol that is not compatible before it sends the configuration. |
| Address of the server | The address where it listens | An address that the process can call, written in the recipe when it is different |
| Secrets | The environment of the server | The environment of the process, read by `EnvResolver`. A container receives it from its declaration. For a child process see d-environment (→ d-environment). |

With `spawner="subprocess"` the recipe does not change. The recipe holds the class, and the server gets the text from it.

#### Declaration of an image

The image is declared on the `application` element, because it belongs to that application. The names in this example are not decided:

```python
# same image: a child process
apps.application(code="alfa", app_class=Alfa, spawner="subprocess")

# different image: the server does not have the code of beta
apps.application(code="beta", app_class="beta.app:Beta", mount="beta",
                 image="registry.example.com/beta:1.4")
```

- The image of `beta` contains Python, kajenn, the package of `beta` and the start command of the light process. That command replaces the `ENTRYPOINT` of the kajenn image. The image contains no `config.py`.
- When the class is text, `code` and `mount` are in the recipe, because the server cannot read them on the class.
- When the class is text, the server knows only the basic words of an application: `parameters`, `request`, `databases` and `plugin_configuration`. The process checks the values when it starts.
- kbus uses `wss://`. A unix socket does not leave the container. `server.kbus` already accepts this address.

- The files are not shared. The `site:` storage and a SQLite database of the server are not in the other container. That application needs a network storage, a network database or a shared volume.

#### Commands to the platform

Direction given by the owner (2026-12-25): kajenn has commands such as "start a container" and "list the containers", in the section `host` of `_server`. The path is `/_server/host/`. kajenn gives only the command. The operating system, Kubernetes, Nomad or a different platform executes it.

The rest of this section is proposed.

*The same command on each platform*

| Command | Operating system | Kubernetes | Nomad |
|---|---|---|---|
| Start | Child process | Pod with the image | Job with the image |
| Stop | End of the process | Deletion of the pod | Stop of the job |
| List | Child processes of kajenn | Pods created by this server | Jobs created by this server |

- The commands have two callers: the server, when it starts a remote application of the recipe, and an administrator, through the route. Both use the same code.
- One class for each platform executes the commands. `Spawner` is this class today, without the list.
- The restart after a failure belongs to the platform when the platform has it. For a child process, kajenn does it as today.
- A command acts only on what this server started. It does not see the other containers of the platform.
- The code for Kubernetes or Nomad is not in the kajenn core. It is loaded only when the recipe names that platform.

- `READ` `src/kajenn/server_app/server_sections/applications_section.py:37` · 2026-12-25 — `_server/applications` already has `add`, `remove`, `enable`, `disable` and `list`. All of them ask for the tag `SERVER_ADMIN`.
- `READ` `src/kajenn/kbus_mixin.py:600` · 2026-12-25 — The server builds the avatar of a kbus call from the tags that the calling process writes in the message. Thus a process can give itself any tag ([kajenn-org/kajenn#58](https://github.com/kajenn-org/kajenn/issues/58)).
- **must-not** — The server does not accept a command to the platform from the process of an application. A tag is not sufficient, because the process writes its own tags. The sender of the message, which kbus writes, identifies the process. *(If not, each remote application could start any image)*

#### Execution group of a user

Need given by the owner (2026-12-25): a request for `sito1.app.acme.com` goes to `sito1`. If the user has the execution group `beta`, the request goes to `sito1_beta`. The address does not change.

- `READ` `src/kajenn/server.py:830` · 2026-12-25 — `demux` selects the application from the path only. At that point the user is not known.
- `READ` `src/kajenn/session/avatar.py:53` · 2026-12-25 — `Avatar.group` exists, but it is the group that gives the tags. It is a different thing from the execution group.

Decided by the owner (2026-12-25): `sito1` is a remote application made with `kajenn-orchestra`, which already has the groups. kajenn does not know the execution groups. It has one process for each application, as today.

*Path of a request*

| Application | Path |
|---|---|
| Simple remote application | kajenn, then the application |
| Remote application made with kajenn-orchestra | kajenn, then the commander of `sito1`, then a worker of the group `standard` or `beta` |

- The cost is one more process, the commander, and one more kbus hop. Only the applications that need groups have this cost.
- A group that declares `engine_factory` has one more process, the template.
- The light process also decreases the memory of the commander.
- Each site has its own commander in its own process. Thus more than one site made with kajenn-orchestra can be on the same server.
- The commander is one for all the groups of a site. Thus the events of the pages can go from one group to the other.

- `READ` `kajenn-orchestra origin/develop 5ec2893: src/kajenn_orchestra/spa_app.py:294` · 2026-12-25 — A group has its own `executable`, the Python interpreter. Thus two versions of a site run at the same time. A group has no word for an image, and its kbus is a unix socket.

These points are necessary before use:

- The assignment of a user to a group at the login. `kajenn-orchestra` has no place that decides it.
- A test of `SpaApplication` with `spawner="subprocess"`. No file of `kajenn-orchestra` contains the word `spawner`.
- The fake parent must also answer `state` and `application_failed`. The inspector and the console of `kajenn-orchestra` read `server.applications`, which the fake parent refuses. They need a different way.
- The option `max_calls` of the remote mount. Its default is 16 requests at the same time for the whole application.

#### Start of the process

1. The spawner starts the process, or the container, with the kbus URL.
2. The process connects and sends its protocol number. The server accepts it, then sends the text of the class, its parameters and the configuration.
3. The process imports the class, builds the application and runs `on_startup`.
4. The process calls `server.joined` with its declarations. After that it receives the requests. If `on_startup` fails, the application is disabled, as in process.

The process always opens the connection. The server never calls the container.

#### Configuration that the process receives

*Sections*

| Section | Sent |
|---|---|
| `site`, `databases`, `storage`, `plugins`, `openapi` | Yes |
| `server` | Yes, without the values that only the main process uses: host, port, session, websocket, kbus certificate and private key |
| `applications.alfa` | Yes, to `alfa`, without the secret of a login client |
| The other branches of `applications`, its `default`, and `middleware` | No |

The path stays `applications.alfa`. Thus `self.config("parameters.title")` does not change.

- `READ` `src/kajenn/auth/mixin.py:114` · 2026-12-25 — The process reads today `cache_ttl` from the `_auth` branch. The server must send this value separately.

Tested on 2026-12-25 between two processes: the configuration gives the same values after the rebuild. Classes travel as text, resolvers as resolvers.

- A section that is not sent is absent complete: literal values, default values of a resolver and names of variables.
- All that is in `applications.alfa` reaches `alfa`, also a literal secret and the default value of a resolver. Do not write a secret of the server there.
- Kajenn has no login client per application today. When it has one, its secret must have a place that is not sent.
- The process loads only the answer to its own request, on the connection that it opened to the server. It refuses a configuration that arrives in another way. With `wss`, it verifies the certificate of the server first.

#### Border between the server and the process

The tests of 2026-12-25 on `develop` showed that each rule is broken today.

- The process of an application accepts messages only from the server.
- The server identifies the process by the sender that kbus writes. It does not use the tags that the process writes.
- The session cookie of the server does not go to the process. A `Set-Cookie` of the process with the same name does not go to the browser.
- The removal of an application cancels its kbus credential. If the process is still connected, the server refuses its messages and closes its streams, also those that are not open yet.
- The removal runs `on_remove` on the real application, one time. `on_shutdown` runs only when the server stops. The server tells the process the reason before it closes the connection.
- An application can remove only itself. It sends a dedicated kbus message, and the server takes the code from the sender. The server answers first, then removes the application. If the answer is lost, the removal continues and the process does not restart.

#### Command from one application to another

```python
await self.server.kbus_call("/beta/total", {"order": 7})
```

The line is the same when `alfa` and `beta` are in process or remote. Two remote processes do not talk directly.

- `READ` `src/kajenn/kbus_mixin.py:569` · 2026-12-25 — In the process of an application, a path outside that application already goes to the server.

#### Order of the work

*Steps*

| Step | Change | Effect |
|---|---|---|
| 1 | `kajenn/__init__.py` loads each name on first use. `from kajenn import X` does not change. `jwt` and `genro_storage` load when they are used. | About 4 MiB less in the process of today (measured). The rest of the saving comes with step 5. |
| 2 | The border between the server and the process, on the process of today. | The rules of the border are true. No effect on memory. |
| 3 | The configuration travels over kbus. A trial runs one application from start to stop, without `config.py`. The server sends the path without the mount, and the process has no `demux`. | The list of what the fake parent must give, before the code moves. |
| 4 | The databases, the threads and the request registry leave `BaseServer` for a common part. `KBusMixin` is divided: the start of the processes stays in the server, the reception of the requests becomes a separate part. | One copy of the code for the server and the fake parent. |
| 5 | The fake parent and the new start command replace `kajenn serve --role`. They follow the contract for the two cases. The spawner is still `subprocess`. | Import cost from 42 MiB (no resolver in the configuration) to 50 MiB (with a resolver and storage). The modules of the other applications are not imported. |
| 6 | Test in CI: the same process in a second container, with a different image, without `config.py` and without the files of the server. The test starts the container. | Proof that the contract is sufficient, before a container spawner exists. The memory is measured there, on Linux. |
| 7 | The spawner that starts a container from the recipe. | The image is declared in the recipe. The process does not change. |

The fake parent is `RemoteParent`, the common part is `ApplicationParent`, and the command is `python -m kajenn.remote` (owner, 2026-12-25). Steps 1 to 5 are complete on the branch `exp/198-light-remote-process`. A minimal process uses 38.4 MiB, and 51.3 before (macOS, median of 7 pairs).

### Decisions

- **d-config-source** `decided` — How does the process receive its configuration?
   1. **The main process sends it over kbus** *(example in the full document)*
   2. **The process reads config.py and keeps its part** *(example in the full document)*
   → Choice: **The main process sends it over kbus** (GP, 2026-12-25)
- **d-session** `decided` — Does the remote application get the session of the server?
   1. **No: request.session stays None**: A SPA application uses its connection. A different application uses a token. This is a declared difference from the in-process case.
   2. **Yes: the session travels with the request**: Chosen first on 2026-12-25, then replaced on the same day.
   → Choice: **No: request.session stays None** (GP, 2026-12-25)
- **d-other-applications** `decided` — What does `self.server.applications` give to an application?
   1. **An error that names kbus_call**: The same line works in process. The error says what to use in its place.
   2. **Only the application itself, as today**: The difference from the in-process case gives no message.
   → Choice: **An error that names kbus_call** (GP, 2026-12-25)
- **d-image** `decided` — Is a different image for an application part of this design?
   1. **Yes: the process is designed for it from the start**
   2. **No: separate work after the light process**
   → Choice: **Yes: the process is designed for it from the start** (GP, 2026-12-25) — If not, the solution risks an immediate change.
- **d-container-owner** `decided` — Who keeps the container of an application in execution: first start, restart and replacement? Constraint of the owner, 2026-12-25: kajenn does not depend on Flux or on another platform. One server can use the two options together.
   1. **Something else: a platform, Docker Compose, systemd or a person** *(example in the full document)*
   2. **kajenn, with a command that each platform executes in its own way** *(example in the full document)*
   3. **The two, also on the same server**
   → Choice: **The two, also on the same server** (GP, 2026-12-25) — The first use has containers prepared by Flux. This work comes after the light process.
- **d-kbus-times** `decided` — Is the time after which kbus closes a connection that does not answer fixed?
   1. **No: it is a parameter of kbus, set in the recipe of kajenn**: Today the total is 50 seconds: 20 between two checks, 20 for the answer and 10 to close. During this time a frozen container keeps its name, and its replacement cannot connect. The names of the parameters are not decided. The defaults do not change, because a short time also disconnects a process that is only busy.
   2. **Yes, as today**
   → Choice: **No: it is a parameter of kbus, set in the recipe of kajenn** (GP, 2026-12-25)
- **d-removal-lasts** `proposed` — How long does the removal of an application last?
   1. **Until the server restarts, as today**: Proposed. After the restart, the recipe decides again. This is the same for an application in process and for a container that the platform keeps in execution. A restart of the container only does not bring the application back.
   2. **Also after the restart**: It needs a permanent register of the removals and a command to enable the application again.
- **d-command-path** `decided` — Where are the commands to the platform?
   1. **In the section host of _server: /_server/host/** *(example in the full document)*
   2. **In a separate application, _host** *(example in the full document)*
   → Choice: **In the section host of _server: /_server/host/** (GP, 2026-12-25)
- **d-execution-group** `decided` — Who sends a user of the execution group `beta` to a different process?
   1. **kajenn-orchestra, inside the application** *(example in the full document)*
   2. **kajenn, with more than one process for an application** *(example in the full document)*
   → Choice: **kajenn-orchestra, inside the application** (GP, 2026-12-25)
- **d-platform-place** `proposed` — Where does the recipe say which platform executes the commands of `/_server/host/`?
   1. **One time, in the configuration of the server**: Proposed. The same recipe runs on a different platform with one changed value. An application with `spawner="subprocess"` is a child process. An application with an image is started by that platform. The two together are an error at boot. Without the two, the application stays in process.
   2. **On each application, with the value of spawner**: One server can use child processes and containers together. A change of platform changes each application.
- **d-environment** `decided` — Which environment variables does a child process receive? Today it inherits all of them, with the secrets of the server.
   1. **The variables of the system, the variables that its configuration reads, and the names listed in the recipe**: The list is for the code and the libraries that read `os.environ`. The word in the recipe is `environment_names` (owner, 2026-12-25).
   2. **All of them, as today**: Nothing breaks. The application can read the secrets of the server.
   → Choice: **The variables of the system, the variables that its configuration reads, and the names listed in the recipe** (GP, 2026-12-25)
- **d-shared-sections** `decided` — Which values of the shared sections does an application receive? Today it receives the key of the storage and the address of each database of the server, also when it does not use them.
   1. **All of them, complete**: The value of `spawner` is sufficient. A literal secret or a default value in `storage` or `databases` reaches each remote application.
   2. **Only the ones that the recipe names for that application**: A secret reaches only the application that needs it. The recipe must name them for each remote application that uses them.
   → Choice: **All of them, complete** (GP, 2026-12-25)
- **d-foreign-applications** `open` — Applications not written with kajenn (WSGI, or ASGI such as Django) do not use `self.server`. Do they get a process with kbus only?
   1. **Yes, as separate work after this proposal**: Proposed. The part that receives the requests from kbus is separate from the fake parent, thus it can be used again.
   2. **No**

### Consequences

- [kajenn-org/kajenn#58](https://github.com/kajenn-org/kajenn/issues/58) already names a container spawner with the image fixed by digest. [kajenn-org/kajenn#187](https://github.com/kajenn-org/kajenn/issues/187) asks for the start of pods from kajenn.
- The test `test_the_external_process_sees_the_whole_configuration` in `tests/core/test_external_application.py` states the opposite rule. It must change.
- The tests of `tests/core/test_external_parity.py` compare the two cases and must stay green. They need new cases for `send_message` and the broadcast.
- The recipes of these two test files define the application class in `config.py`. With the option d-config-source-server (→ d-config-source-server) those classes must move to a module.
- With the same option, [kajenn-org/kajenn#146](https://github.com/kajenn-org/kajenn/issues/146) gets one condition: the class is in a module that Python can import.
- One `demux` for each request removes the double rule found in [kajenn-org/kajenn#197](https://github.com/kajenn-org/kajenn/issues/197).
- Until the review of the tasks, a task that a remote application starts can fail. In one run, 10 of 20 tasks failed because the main process took them.

### Related documents

- `proposal/application-identity` — Identity, avatar and tags of the applications
