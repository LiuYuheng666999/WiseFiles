import argparse
import sys
from pathlib import Path

from .state import data_directory


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if "--cold-worker" in argv or "--cold-unregister" in argv:
        parser = argparse.ArgumentParser()
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--cold-worker", action="store_true")
        mode.add_argument("--cold-unregister", action="store_true")
        parser.add_argument("--home", type=Path, default=data_directory())
        args = parser.parse_args(argv)
        if args.cold_unregister:
            from .cold_windows import unregister_installation
            unregister_installation()
            return 0
        from .cold_policy import run_worker
        return run_worker(args.home)
    from .app import main as desktop_main
    return desktop_main(argv)

if __name__ == "__main__":
    raise SystemExit(main())
