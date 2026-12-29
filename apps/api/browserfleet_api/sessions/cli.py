"""Admin CLI commands for the master keys of saved states (ADR-0020).

Neither command prints a key.
"""

import argparse
import base64
import json
import os
import re
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.log import cli_actor, record
from browserfleet_api.db.config import get_database_url
from browserfleet_api.db.models import SessionSnapshot
from browserfleet_api.db.session import create_engine, create_session_factory
from browserfleet_api.sessions.crypto import KEY_BYTES, SealError, associated_data
from browserfleet_api.sessions.keys import (
    KEY_FILE_ENV,
    KeyProvider,
    KeyringFile,
    SessionKeyError,
    load_key_provider,
)

_KEY_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


def add_session_commands(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]",  # pyright: ignore[reportPrivateUsage]
) -> None:
    """Add the commands; each sets ``run``, which returns the lines to print."""
    generate = commands.add_parser(
        "generate-session-key",
        help=(
            "make the key file of persistent sessions, or add a new key to it; "
            "losing the file loses every saved session"
        ),
    )
    generate.add_argument(
        "--key-file",
        help=f"an absolute path; without it, what {KEY_FILE_ENV} names",
    )
    generate.add_argument(
        "--key-id", help="1 to 64 letters, digits, '.', '_' or '-' (default: k1, k2...)"
    )
    generate.set_defaults(run=_generate_session_key)

    rewrap = commands.add_parser(
        "rewrap-session-keys",
        help=(
            f"wrap every stored data key with the active key of {KEY_FILE_ENV}, "
            "so that an old key can be removed; saved states are not re-encrypted"
        ),
    )
    rewrap.set_defaults(run=_rewrap_session_keys)


def _generate_session_key(args: argparse.Namespace) -> str:
    name = (args.key_file or os.environ.get(KEY_FILE_ENV, "")).strip()
    if not name:
        raise ValueError(f"give --key-file, or set {KEY_FILE_ENV}")
    path = Path(name).resolve()
    try:
        document = _read(path) if path.exists() else None
        keys: dict[str, str] = {} if document is None else document["keys"]
        key_id: str = args.key_id or _next_id(keys)
        if not _KEY_ID.fullmatch(key_id):
            raise ValueError("a key ID is 1 to 64 letters, digits, '.', '_' or '-'")
        if key_id in keys:
            raise ValueError(f"the file already has a key '{key_id}'")
        keys[key_id] = base64.b64encode(os.urandom(KEY_BYTES)).decode()
        active: str = key_id if document is None else document["active"]
        _write(path, {"active": active, "keys": keys})
    except SessionKeyError as error:
        raise ValueError(f"{path}: {error}; nothing was changed") from None
    except OSError as error:
        raise ValueError(
            f"{path}: the key file could not be written ({type(error).__name__})"
        ) from None
    if document is None:
        state = "It is the active key of a new file."
    else:
        state = (
            f"'{active}' stays the active key. Give the file to every API process and "
            f'restart it, then set "active" to "{key_id}", restart them again and '
            "run rewrap-session-keys."
        )
    return (
        f"Key '{key_id}' written to {path}. {state}\n"
        "Back the file up, apart from the database: without it every saved session "
        "is lost, and with it and a database backup every one can be opened."
    )


def _read(path: Path) -> dict[str, Any]:
    KeyringFile.read(path)  # raises for a file that cannot be used
    return json.loads(path.read_bytes().decode("utf-8-sig"))


def _next_id(keys: dict[str, str]) -> str:
    number = len(keys) + 1
    while f"k{number}" in keys:
        number += 1
    return f"k{number}"


def _write(path: Path, document: dict[str, Any]) -> None:
    """Replace the file in one step, readable by its owner only (not on Windows)."""
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump(document, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _rewrap_session_keys(args: argparse.Namespace) -> str:
    try:
        provider = load_key_provider()
    except SessionKeyError as error:
        raise ValueError(str(error)) from None
    if provider is None:
        raise ValueError(f"set {KEY_FILE_ENV} to the key file")
    engine = create_engine(get_database_url())
    try:
        rewrapped, failed = _rewrap(create_session_factory(engine), provider)
    finally:
        engine.dispose()
    text = f"{rewrapped} data key(s) are now wrapped with '{provider.active_key_id}'."
    if failed:
        raise ValueError(
            f"{text} {failed} could not be: keep the old keys. Their key is missing "
            "from the file, or the stored value is damaged."
        )
    return text


def _rewrap(factory: sessionmaker[Session], provider: KeyProvider) -> tuple[int, int]:
    """One row per transaction, so that a revocation is never held up for long."""
    stale = (
        SessionSnapshot.wrapped_key.is_not(None),
        SessionSnapshot.key_id != provider.active_key_id,
    )
    with factory() as session:
        ids: list[UUID] = list(
            session.scalars(select(SessionSnapshot.id).where(*stale))
        )
    rewrapped = failed = 0
    for snapshot_id in ids:
        with factory.begin() as session:
            # Read again under the lock: a revocation may have destroyed the key.
            snapshot = session.scalars(
                select(SessionSnapshot)
                .where(SessionSnapshot.id == snapshot_id, *stale)
                .with_for_update(key_share=True)
            ).one_or_none()
            if snapshot is None or snapshot.wrapped_key is None:
                continue
            bound = associated_data(
                tenant_id=snapshot.tenant_id,
                session_id=snapshot.session_id,
                generation=snapshot.generation,
                version=snapshot.version,
            )
            try:
                data_key = provider.unwrap(snapshot.key_id, snapshot.wrapped_key, bound)
            except (SessionKeyError, SealError):
                failed += 1
                continue
            snapshot.key_id, snapshot.wrapped_key = provider.wrap(data_key, bound)
            record(
                session,
                cli_actor(),
                tenant_id=snapshot.tenant_id,
                action=Action.SESSION_KEY_REWRAPPED,
                target_id=snapshot.session_id,
                generation=snapshot.generation,
                version=snapshot.version,
            )
            rewrapped += 1
    return rewrapped, failed
