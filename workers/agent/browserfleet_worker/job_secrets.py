"""Secrets that a job names and only this worker holds, one file for each value.

``BROWSERFLEET_SECRETS_DIR`` names a folder with these files and a ``secrets.json``,
which says for each secret which workflows may use it and on which websites it may be
typed. A workflow types a secret with ``JobSecrets.fill``; nothing returns its value.
That guides authors. It is no barrier against approved code, which runs as the user
that can read the folder.

No error made here holds a value, not even in its cause, context or the local variables
of its frames: errors of Playwright and of the UTF-8 decoder can hold it. Two others can
have one in the variables of their frames, never in their text: the cancellation of a
``fill`` from outside, and the TypeError of ``clean``. So never record frame variables.

``ExecutionManager`` reads the folder at the start and the values for each job. While a
job has its secrets, every log line of the worker is searched for them.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import stat
import sys
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, NoReturn, cast
from urllib.parse import quote, quote_plus

from playwright.async_api import ElementHandle, Locator
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from browserfleet_worker.workflows.base import SECRET_NAME, WorkflowExecutionError

SECRETS_DIR_ENV = "BROWSERFLEET_SECRETS_DIR"
RULES_FILE = "secrets.json"
REDACTED = "[redacted]"

_MAX_RULES_BYTES = 256 * 1024
_MAX_VALUE_BYTES = 8192
# The names go into the registration message, which may have 64 KiB in all.
_MAX_SECRETS = 200
# A shorter value is common text, such as a PIN that is also an amount.
_MIN_SEARCHED = 8


class SecretFolderError(ValueError):
    """The folder cannot be used, so the worker must not start. Holds no value."""


class SecretError(Exception):
    """A job's secret cannot be used. Names the workflow's field, never a value."""

    code: ClassVar[str]


class SecretUnavailableError(SecretError):
    """This worker does not have the value now; another one, or this one later, may."""

    code = "SECRET_UNAVAILABLE"


class SecretNotAllowedError(SecretError):
    """The rules do not allow it, here or on any worker with the same rules."""

    code = "SECRET_NOT_ALLOWED"


# ------------------------------------------------------------------------ websites

_LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
_ORIGIN = re.compile(
    rf"(https?)://(\[[0-9a-f:]+\]|{_LABEL}(?:\.{_LABEL})*)(?::([1-9][0-9]{{0,4}}))?"
)
_DEFAULT_PORTS = {"http": "80", "https": "443"}


def is_exact_origin(text: str) -> bool:
    """Whether this is scheme, host and port just as a browser writes them.

    So two of them are the same website only if they are the same text.
    """
    match = _ORIGIN.fullmatch(text)
    if match is None:
        return False
    scheme, host, port = match.groups()
    if port is not None and (port == _DEFAULT_PORTS[scheme] or int(port) > 65535):
        return False
    try:
        if host.startswith("["):
            address = ipaddress.IPv6Address(host[1:-1])
            return address.ipv4_mapped is None and address.compressed == host[1:-1]
        if re.fullmatch(r"[0-9]+|0x[0-9a-f]*", host.rpartition(".")[2]):
            # A browser reads this as an IPv4 address, in whatever form it is.
            return str(ipaddress.IPv4Address(host)) == host
    except ValueError:
        return False
    return len(host) <= 253


def page_origin(url: str) -> str | None:
    """The website of a document's address, or None for all but http and https.

    ``about:blank`` and ``about:srcdoc`` are None although they belong to the page
    that made them: the address does not say which one that is.
    """
    match = re.match(r"(https?://)([^/?#\\]*)(?:[/?#]|\Z)", url)
    if match is None:
        return None
    origin = match[1] + match[2].rpartition("@")[2]
    return origin if is_exact_origin(origin) else None


# --------------------------------------------------------------------------- files


class _Unreadable(Exception):
    """Why a file of the folder cannot be used, to follow "its file"."""


# O_NONBLOCK: opening a named pipe would otherwise wait for a writer. O_BINARY:
# Windows would otherwise change line ends and stop at a Ctrl+Z.
_FLAGS = os.O_RDONLY | sum(
    cast(int, getattr(os, name, 0))  # each system has some of them
    for name in ("O_BINARY", "O_NOINHERIT", "O_CLOEXEC", "O_NOFOLLOW", "O_NONBLOCK")
)


def _open_to(everyone: int, info: os.stat_result, path: Path) -> bool:
    """Whether every user of this machine has this permission, by the file's mode.

    A mount that is read-only is left out: a container platform made it, whose modes
    say nothing about the machine (Docker Desktop shows 0777, Kubernetes 0644). On
    Windows the mode does not show the permissions, so they are not checked.
    """
    if sys.platform == "win32":
        return False
    if not info.st_mode & everyone:
        return False
    return not os.statvfs(path).f_flag & os.ST_RDONLY


def _read(folder: Path, name: str, limit: int) -> bytes:
    """The content of one file, which must be inside the folder, links included.

    Links inside it are needed: Kubernetes puts each secret behind two.
    """
    try:
        root = folder.resolve(strict=True)
        path = (folder / name).resolve(strict=True)
        if not path.is_relative_to(root):
            raise _Unreadable("is a link that leads out of the folder")
        descriptor = os.open(path, _FLAGS)
    except FileNotFoundError:
        raise _Unreadable("is missing") from None
    except (OSError, RuntimeError) as error:
        raise _Unreadable(f"cannot be opened ({type(error).__name__})") from None
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise _Unreadable("is not an ordinary file")
        if _open_to(stat.S_IWOTH, before, path):
            raise _Unreadable("can be changed by every user of this machine")
        if before.st_size > limit:
            raise _Unreadable("is too large")
        with open(descriptor, "rb", closefd=False) as file:
            data = file.read(limit + 1)
        after = os.fstat(descriptor)
    except OSError as error:
        raise _Unreadable(f"cannot be read ({type(error).__name__})") from None
    finally:
        os.close(descriptor)
    if len(data) != before.st_size or (before.st_size, before.st_mtime_ns) != (
        after.st_size,
        after.st_mtime_ns,
    ):
        raise _Unreadable("was being changed")
    return data


def _decoded(data: bytes) -> str | None:
    """None if it is not UTF-8. The decoder's error holds the data, so it ends here."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _value(data: bytes) -> str:
    """The value in a file: its text without one line break at the end."""
    text = _decoded(data)
    if text is None or "\0" in text:
        raise _Unreadable("is not UTF-8 text")
    if text.startswith("\ufeff"):
        # Some Windows editors add it. Unseen, it would be part of the password.
        raise _Unreadable("starts with a byte order mark: save it as UTF-8 without one")
    text = text.removesuffix("\n").removesuffix("\r") if text.endswith("\n") else text
    if not text:
        raise _Unreadable("is empty")
    if len(text.encode()) > _MAX_VALUE_BYTES:
        raise _Unreadable("is too large")
    return text


# --------------------------------------------------------------------------- rules

_FILE = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9._-]{0,253}[A-Za-z0-9_-])?")
# Windows opens a device for these names, whatever follows a dot.
_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class _Rule:
    file: str
    workflows: frozenset[str]
    origins: frozenset[str]


def _document(data: bytes) -> Any:
    """The JSON document. Its errors hold the text, where someone may have put a
    value by mistake, so only the line is taken from them."""
    repeated = False

    def once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal repeated
        found = dict(pairs)
        repeated = repeated or len(found) != len(pairs)
        return found

    document: Any = None
    problem: str | None = None
    text = _decoded(data)
    if text is None or text.startswith("\ufeff"):
        problem = "it is not UTF-8 text without a byte order mark"
    else:
        try:
            document = json.loads(text, object_pairs_hook=once)
        except json.JSONDecodeError as error:
            problem = f"it is not valid JSON (line {error.lineno})"
        except (ValueError, RecursionError):
            problem = "it is not valid JSON"
    if problem is None and repeated:
        # Python would silently take the last one.
        problem = "a name appears twice in one object"
    if problem is not None:
        raise SecretFolderError(problem)
    return document


def _texts(value: Any) -> list[str] | None:
    """A list of at least one text, or None."""
    if not isinstance(value, list) or not value:
        return None
    items = cast(list[Any], value)
    return items if all(isinstance(item, str) for item in items) else None


def _rule(entry: Any) -> _Rule | str:
    """One entry, or what is wrong with it. The text quotes nothing from the entry."""
    if not isinstance(entry, dict):
        return "it must be an object"
    fields = cast(dict[str, Any], entry)
    if set(fields) != {"file", "workflows", "origins"}:
        return "it must have exactly the fields file, workflows and origins"
    file = fields["file"]
    if (
        not isinstance(file, str)
        or not _FILE.fullmatch(file)
        or _DEVICE.fullmatch(file)
        or file.casefold() == RULES_FILE
    ):
        return "file must be a plain file name in the folder"
    workflows = _texts(fields["workflows"])
    if workflows is None or any(
        not name or name != name.strip() or "*" in name for name in workflows
    ):
        return "workflows must list at least one workflow by its exact name"
    origins = _texts(fields["origins"])
    if origins is None or not all(is_exact_origin(origin) for origin in origins):
        return (
            "origins must list at least one website as a browser writes it, such as "
            "https://portal.example.com or https://portal.example.com:8443: lower "
            "case, no path, no final slash, no wildcard, no default port"
        )
    return _Rule(file, frozenset(workflows), frozenset(origins))


def _rules(data: bytes) -> dict[str, _Rule]:
    document = _document(data)
    if not isinstance(document, dict) or set(cast(dict[str, Any], document)) != {
        "version",
        "secrets",
    }:
        raise SecretFolderError("it must have exactly the fields version and secrets")
    fields = cast(dict[str, Any], document)
    if type(fields["version"]) is not int or fields["version"] != 1:
        raise SecretFolderError("version must be 1")
    if not isinstance(fields["secrets"], dict):
        raise SecretFolderError("secrets must be an object")
    entries = cast(dict[str, Any], fields["secrets"])
    if len(entries) > _MAX_SECRETS:
        raise SecretFolderError(f"it has more than {_MAX_SECRETS} secrets")
    rules: dict[str, _Rule] = {}
    for number, (name, entry) in enumerate(entries.items(), start=1):
        if not SECRET_NAME.fullmatch(name):
            raise SecretFolderError(
                f"the name of entry {number} must be 1 to 100 of a-z, 0-9, '.', '_' "
                "and '-', and start with a letter or digit"
            )
        rule = _rule(entry)
        if isinstance(rule, str):
            raise SecretFolderError(f"secret {name}: {rule}")
        rules[name] = rule
    return rules


class SecretFolder:
    """The rules, read once, and the values, read again for each job.

    So a changed value needs no restart, and a changed rule does.
    """

    def __init__(self, path: Path) -> None:
        """Raises SecretFolderError."""
        if not path.is_absolute():
            raise SecretFolderError(f"{SECRETS_DIR_ENV} must be an absolute path")
        problem: str | None = None
        rules: dict[str, _Rule] = {}
        try:
            info = path.stat()
            if not stat.S_ISDIR(info.st_mode):
                problem = "it is not a folder"
            elif not info.st_mode & stat.S_ISVTX and _open_to(stat.S_IWOTH, info, path):
                problem = "every user of this machine can change it"
            else:
                rules = _rules(_read(path, RULES_FILE, _MAX_RULES_BYTES))
        except OSError as error:
            problem = f"it cannot be opened ({type(error).__name__})"
        except _Unreadable as error:
            problem = f"its {RULES_FILE} {error}"
        except SecretFolderError as error:
            problem = f"its {RULES_FILE} is refused: {error}"
        if problem is not None:
            raise SecretFolderError(f"the folder in {SECRETS_DIR_ENV}: {problem}")
        self._path = path
        self._rules = rules

    @property
    def names(self) -> list[str]:
        """The names of the secrets, sorted. They are not secret."""
        return sorted(self._rules)

    def rule(self, name: str) -> _Rule | None:
        return self._rules.get(name)

    def read(self, rule: _Rule) -> str:
        """The value as it is now. Raises _Unreadable."""
        return _value(_read(self._path, rule.file, _MAX_VALUE_BYTES + 2))

    def warnings(self) -> list[str]:
        """What the operator should know at the start, without any value."""
        found: list[str] = []
        for name, rule in sorted(self._rules.items()):
            if any(origin.startswith("http://") for origin in rule.origins):
                found.append(
                    f"secret {name} may be typed on an http website, where anyone on "
                    "the network path can read it"
                )
            path = self._path / rule.file
            try:
                readable = _open_to(stat.S_IROTH, path.stat(), path)
            except OSError as error:
                found.append(
                    f"secret {name} has no usable file ({type(error).__name__})"
                )
                continue
            if readable:
                found.append(f"every user of this machine can read secret {name}")
        return found


def load_secret_folder(environment: Mapping[str, str]) -> SecretFolder | None:
    """The folder this worker was given, or None. Raises SecretFolderError."""
    path = environment.get(SECRETS_DIR_ENV, "").strip()
    return SecretFolder(Path(path)) if path else None


# --------------------------------------------------------------------- one job's


class _Secret:
    """A value and where it may be typed. Not shown, copied or stored by accident."""

    __slots__ = ("_text", "origins")

    def __init__(self, text: str, origins: frozenset[str]) -> None:
        self._text = text
        self.origins = origins

    def reveal(self) -> str:
        return self._text

    def __repr__(self) -> str:
        return "<secret>"

    def __reduce__(self) -> NoReturn:
        raise TypeError("a secret cannot be copied or stored")


def _forms(value: str) -> set[str]:
    """The ways in which an exact copy of a value is written."""
    forms: set[str] = set()
    for text in (value, value.replace("\r\n", "\n")):  # as a page's text area has it
        forms |= {
            text,
            json.dumps(text)[1:-1],
            json.dumps(text, ensure_ascii=False)[1:-1],
            quote(text),
            quote(text, safe=""),
            quote(text, safe="!'()*"),  # JavaScript's encodeURIComponent
            quote_plus(text, safe="*").replace("~", "%7E"),  # a submitted form
        }
    return forms


class JobSecrets:
    """The secrets of one run of one workflow."""

    def __init__(self, secrets: Mapping[str, _Secret]) -> None:
        self._secrets = dict(secrets)
        self._fields: list[Locator] = []
        searched: set[str] = set()
        short: set[str] = set()
        for secret in self._secrets.values():
            text = secret.reveal()
            (searched if len(text) >= _MIN_SEARCHED else short).update(_forms(text))
        # The longest first: one value can be part of another. Not a compiled
        # pattern: ``re`` would keep it, value and all, after the job.
        self._searched = sorted(searched, key=len, reverse=True)
        # Compared without the space around it, on both sides. Not an empty text: a
        # value of spaces would then remove every empty one.
        self._short = short | {form.strip() for form in short} - {""}

    def __repr__(self) -> str:
        return f"<JobSecrets {sorted(self._secrets)}>"

    @property
    def fields(self) -> list[Locator]:
        """What a secret was typed into, or may have been, to be masked in
        screenshots. A locator is looked up again there: it no longer finds a field
        that the page has renamed or replaced."""
        return list(self._fields)

    async def fill(
        self, field: Locator, name: str, *, timeout_seconds: float = 30
    ) -> None:
        """Type the secret ``name`` into ``field``, if its page is on a listed website.

        Raises SecretNotAllowedError, or WorkflowExecutionError if it cannot be typed.
        """
        secret = self._secrets.get(name)
        if secret is None:
            raise SecretNotAllowedError(
                "the workflow uses a secret it does not declare"
            )
        self._fields.append(field)  # first: a fill that fails may have set it
        problem = await _fill(field, secret, timeout_seconds)
        # Raised here, where no frame below holds the value.
        if problem == _WRONG_WEBSITE:
            raise SecretNotAllowedError(f"secret '{name}': {problem}")
        if problem is not None:
            raise WorkflowExecutionError(f"secret '{name}': {problem}")

    def clean(self, data: Any) -> Any:
        """A copy of JSON data without the values, in texts and in names of fields.

        Finds exact copies only, not a value that is split, cut or changed. So clean
        a text before cutting it. A value shorter than 8 characters is removed only
        where it is the whole text. Raises TypeError for what is not JSON data: its
        text form is made later, where nobody would search it.
        """
        if isinstance(data, str):
            return self._clean_text(data)
        if data is None or isinstance(data, bool):
            return data
        if isinstance(data, int | float):
            return REDACTED if str(data) in self._searched else data
        if isinstance(data, list | tuple):
            return [self.clean(item) for item in cast(list[Any], data)]
        if isinstance(data, dict):
            cleaned: dict[str, Any] = {}
            for key, item in cast(dict[Any, Any], data).items():
                if not isinstance(key, str):
                    raise TypeError("the names of fields must be text")
                name = free = self._clean_text(key)
                number = 2
                while free in cleaned:  # two names that differed only in the value
                    free = f"{name}-{number}"
                    number += 1
                cleaned[free] = self.clean(item)
            return cleaned
        raise TypeError(f"not JSON data: {type(data).__name__}")

    def clean_text(self, text: str) -> str:
        """As ``clean``, for one text."""
        return self._clean_text(text)

    def _clean_text(self, text: str) -> str:
        return _without(text, self._searched, self._short)

    def hide_in_logs(self) -> None:
        """From now on ``redact_open`` removes these values too."""
        global _open
        _open = (*_open, self)

    def stop_hiding(self) -> None:
        global _open
        _open = tuple(one for one in _open if one is not self)

    @staticmethod
    def redact_open(text: str) -> str:
        """``text`` without the values of any run that is going on: for every log
        line."""
        runs = _open
        if not runs:
            return text
        # Together: one run's value can be part of another's.
        searched = {form for run in runs for form in run._searched}
        short = {form for run in runs for form in run._short}
        return _without(text, sorted(searched, key=len, reverse=True), short)


def _without(text: str, searched: list[str], short: set[str]) -> str:
    """``searched`` is removed wherever it stands, the longest first; ``short`` only
    where it is the whole text."""
    if text in short or text.strip() in short:
        return REDACTED
    # In pieces, so that a value is not looked for inside the replacement.
    pieces = [text]
    for form in searched:
        pieces = [part for piece in pieces for part in piece.split(form)]
    return REDACTED.join(pieces)


# The secrets of the runs that are going on, of the whole process and not of one task:
# a line written by a task that an earlier run started, such as one of the browser
# driver's, must not hold them either. Replaced whole, as other threads read it.
_open: tuple[JobSecrets, ...] = ()


def open_job_secrets(
    folder: SecretFolder | None,
    workflow: str,
    declared: Collection[str],
    references: Mapping[str, str],
) -> JobSecrets:
    """Read the secrets of one run. ``references`` maps the workflow's own names to
    names in the folder. Raises SecretError, before anything is read if a rule forbids
    it. Reads files, so call it in a thread: a slow disk would hold up heartbeats.
    """
    if set(references) != set(declared):
        # The names in the job are its own text, so only the workflow's are shown.
        wanted = ", ".join(sorted(declared)) or "none"
        raise SecretNotAllowedError(
            f"the job must name exactly the secrets this workflow uses: {wanted}"
        )
    rules: dict[str, _Rule] = {}
    for name, reference in sorted(references.items()):
        rule = folder.rule(reference) if folder is not None else None
        if rule is None:
            raise SecretUnavailableError(
                f"secret '{name}': this worker does not have it"
            )
        if workflow not in rule.workflows:
            raise SecretNotAllowedError(
                f"secret '{name}': it is not listed for this workflow"
            )
        rules[name] = rule
    secrets: dict[str, _Secret] = {}
    for name, rule in rules.items():
        assert folder is not None
        problem: str | None = None
        try:
            secrets[name] = _Secret(folder.read(rule), rule.origins)
        except _Unreadable as error:
            problem = str(error)
        if problem is not None:
            raise SecretUnavailableError(f"secret '{name}': its file {problem}")
    return JobSecrets(secrets)


_WRONG_WEBSITE = "the field is not on a website listed for it"
_PROBLEMS = {
    "kind": "the field is not a text field",
    "changed": "the page changed the field before it could be filled",
    "altered": "the field cannot hold the value unchanged",
}


async def _fill(field: Locator, secret: _Secret, timeout_seconds: float) -> str | None:
    """Returns what went wrong, or None. Never raises what Playwright raised: its text
    can quote the value."""
    milliseconds = timeout_seconds * 1000
    try:
        async with asyncio.timeout(timeout_seconds):
            # One element of one document. After a navigation it is gone, and nothing
            # can be set in it: the check cannot be outrun by loading another page.
            element = await field.element_handle(timeout=milliseconds)
            await element.wait_for_element_state("visible", timeout=milliseconds)
            await element.wait_for_element_state("editable", timeout=milliseconds)
            frame = await element.owner_frame()
            origin = page_origin(frame.url) if frame is not None else None
            if origin is None or origin not in secret.origins:
                return _WRONG_WEBSITE
            answer = await _set_field(element, secret.reveal(), origin)
    except (TimeoutError, PlaywrightTimeoutError):
        return "the field was not ready in time"
    except Exception:  # noqa: BLE001
        return "the field could not be filled"
    if answer == "filled":
        return None
    # The page can make the script answer anything, so its answer is not repeated.
    return _PROBLEMS.get(str(answer), "the field could not be filled")


async def _set_field(element: ElementHandle, value: str, origin: str) -> object:
    """Set the value of this one element, and tell the page, as React needs it too.

    Not Playwright's ``fill``: that types into whatever has the focus, and a frame of
    another website took the value in 151 of 200 tries by grabbing it. This script
    runs in one piece, so nothing can move the focus or the document meanwhile.

    This is the only script that the worker runs in a page, and it is a literal here:
    ``test_no_dynamic_code.py`` allows no other. It runs among the page's own scripts,
    which can replace what it uses and see the value: the listed website gets it anyway.
    """
    return await element.evaluate(
        """(field, [value, origin]) => {
            const kinds = ["text", "password", "email", "tel", "url", "search", "number"];
            const area = field instanceof HTMLTextAreaElement;
            if (!area && !(field instanceof HTMLInputElement && kinds.includes(field.type)))
                return "kind";
            const ready = () => location.origin === origin
                && field.ownerDocument === document && field.isConnected
                && !field.matches(":disabled") && !field.readOnly;
            if (!ready()) return "changed";
            field.focus();  // runs the page's own handlers
            if (!ready()) return "changed";
            if (field.maxLength >= 0 && value.length > field.maxLength) return "altered";
            // The browser's own setter: React puts one of its own on the element, and
            // would take a value set through that for one it already knows.
            const type = area ? HTMLTextAreaElement : HTMLInputElement;
            const own = Object.getOwnPropertyDescriptor(type.prototype, "value");
            const before = own.get.call(field);
            own.set.call(field, value);
            const wanted = area ? value.replace(/\\r\\n?/g, "\\n") : value;
            if (own.get.call(field) !== wanted) {
                own.set.call(field, before);
                return "altered";
            }
            field.dispatchEvent(new Event("input", {bubbles: true, composed: true}));
            field.dispatchEvent(new Event("change", {bubbles: true}));
            return "filled";
        }""",
        [value, origin],
    )
