"""Entry point of the installed JustCreate(.exe): the background app, or register / unregister
(what the installer and uninstaller run)."""

import os
import sys

# A windowed executable has no console streams; logging must still have somewhere to write.
for _name in ("stdout", "stderr"):
    if getattr(sys, _name) is None:
        setattr(sys, _name, open(os.devnull, "w", encoding="utf-8"))  # noqa: SIM115

if len(sys.argv) > 1 and sys.argv[1] in ("register", "unregister"):
    from worker.install import main as install_main

    raise SystemExit(install_main(sys.argv[1:]))

from worker.desktop import main  # noqa: E402

raise SystemExit(main())
