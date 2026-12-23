# app/realtime/__init__.py
"""Live updates: saved changes are announced so open screens refresh themselves.

Importing this package registers the change listener (see changes.py).
"""
from app.realtime import changes as _changes  # noqa: F401  (registers the flush listener)
