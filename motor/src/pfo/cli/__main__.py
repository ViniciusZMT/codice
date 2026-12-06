"""Support the legacy `python -m pfo.cli` entrypoint."""

from pfo.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
