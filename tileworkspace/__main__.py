"""Allow ``python -m tileworkspace`` from the /workspace checkout."""

from tileworkspace import main

if __name__ == "__main__":
    raise SystemExit(main())
