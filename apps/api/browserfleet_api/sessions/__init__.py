"""Persistent browser sessions (ADR-0020).

A session is a saved login: the browser state that a later job starts with. The worker
seals and opens it; the API keeps the keys and decides who may hold one.
"""
