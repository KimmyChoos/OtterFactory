"""Standalone module entry point: python3 -m tracker --db <path> ..."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    main()
