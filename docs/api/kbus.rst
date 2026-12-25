KajennBus and communication
===========================

The `KBusMixin`, which carries the server over the `kbus` library
(https://github.com/kajenn-org/kajenn-kbus): it adds `kbus_call`, `kbus_post`,
`serve_kbus_call` and `serve_kbus_message` to the server.

.. automodule:: kajenn.kbus_service
   :members:
   :show-inheritance:

.. automodule:: kajenn.kbus_mixin
   :members:
   :show-inheritance:

The process of a remote application hosts it over a `RemoteParent`.

.. automodule:: kajenn.remote.parent
   :members:
   :show-inheritance:

Applications in their own process
---------------------------------

.. automodule:: kajenn.remote_application
   :members:
   :show-inheritance:

.. automodule:: kajenn.spawner
   :members:
   :show-inheritance:
