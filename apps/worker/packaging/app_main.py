"""Entry point of the installed JustCreate(.exe): the background app, or register / unregister
(what the installer and uninstaller run)."""

import os
import sys

# A windowed executable has no console streams; logging must still have somewhere to write.
for _name in ("stdout", "stderr"):
    if getattr(sys, _name) is None:
        setattr(sys, _name, open(os.devnull, "w", encoding="utf-8"))  # noqa: SIM115

# The desktop app runs in the background next to everything else on the computer: one BLAS thread per
# job (numpy / scikit-learn), set before numpy loads. Many threads per runner exhausted OpenBLAS's
# buffers on a busy machine and killed the process.
for _var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_var, "1")

if len(sys.argv) > 1 and sys.argv[1] in ("register", "unregister"):
    from worker.install import main as install_main

    raise SystemExit(install_main(sys.argv[1:]))

from worker.desktop import main  # noqa: E402

raise SystemExit(main())
