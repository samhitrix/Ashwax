"""AshwaX watcher: a separate, read-only process that runs checks on the trading system and alerts.

It never places, changes or cancels an order and never imports an order path
(enforced by tests/unit/watcher/test_import_guard.py). Run: ``python -m src.watcher``.
"""
