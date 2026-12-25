# pyright: reportPrivateUsage=false
"""Secrets of a job: the folder, its rules, typing a value and keeping it out.

All values are made up. The tests that need a browser are skipped without Chromium
(``pnpm run browsers:install``), but fail in CI.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import pickle
import sys
import threading
import traceback
from collections.abc import Awaitable, Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import quote, quote_plus

import pytest
from browserfleet_worker import job_secrets
from browserfleet_worker.job_secrets import (
    REDACTED,
    SECRETS_DIR_ENV,
    JobSecrets,
    SecretFolder,
    SecretFolderError,
    SecretNotAllowedError,
    SecretUnavailableError,
    is_exact_origin,
    load_secret_folder,
    open_job_secrets,
    page_origin,
)
from browserfleet_worker.workflows.base import WorkflowExecutionError
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

VALUE = 'made-up "p@ss/w%rd" \u00e9'
SITE = "https://portal.example.com"
WORKFLOW = "invoice_extraction"


# ------------------------------------------------------------------------- helpers


def _entry(**changes: Any) -> dict[str, Any]:
    return {"file": "portal", "workflows": [WORKFLOW], "origins": [SITE], **changes}


def _write(folder: Path, value: bytes | None = None, **entries: Any) -> Path:
    """A folder with the secret ``portal`` or with these entries."""
    rules = {"version": 1, "secrets": entries or {"portal": _entry()}}
    (folder / "secrets.json").write_text(json.dumps(rules), encoding="utf-8")
    (folder / "portal").write_bytes(VALUE.encode() if value is None else value)
    return folder


def _open(folder: Path | SecretFolder) -> JobSecrets:
    loaded = SecretFolder(folder) if isinstance(folder, Path) else folder
    return open_job_secrets(loaded, WORKFLOW, {"password"}, {"password": "portal"})


def _held(secrets: JobSecrets) -> str:
    return secrets._secrets["password"].reveal()


def _secrets(value: str = VALUE, *origins: str) -> JobSecrets:
    secret = job_secrets._Secret(value, frozenset(origins or (SITE,)))
    return JobSecrets({"password": secret})


def _everything(error: BaseException) -> str:
    """All that a log could show of an error, with the variables of its frames but
    for those of this file: the tests hold the values themselves."""
    frames = (
        (frame, line)
        for frame, line in traceback.walk_tb(error.__traceback__)
        if frame.f_code.co_filename != __file__
    )
    shown = traceback.StackSummary.extract(frames, capture_locals=True)
    text = "".join(shown.format()) + f"{error!r} {error}"
    for other in (error.__cause__, error.__context__):
        if other is not None:
            text += _everything(other)
    return text


def _assert_silent(error: BaseException, value: str = VALUE) -> None:
    text = _everything(error)
    for form in (value, repr(value)[1:-1], json.dumps(value)[1:-1]):
        assert form not in text


def _link(link: Path, target: Path | str, *, folder: bool = False) -> None:
    """Through ``Path``: Windows does not follow a link whose target is written with ``/``."""
    try:
        link.symlink_to(Path(target), target_is_directory=folder)
    except OSError:
        if sys.platform != "win32":
            raise
        pytest.skip("this Windows account may not make links")


# ------------------------------------------------------------------------ websites


@pytest.mark.parametrize(
    "origin",
    [
        "https://portal.example.com",
        "https://portal.example.com:8443",
        "http://127.0.0.1:8000",
        "https://localhost",
        "https://[::1]:8443",
        "https://xn--bcher-kva.example",
        "https://my_host.internal",
    ],
)
def test_an_exact_website_is_accepted(origin: str) -> None:
    assert is_exact_origin(origin)
    assert page_origin(f"{origin}/login?next=https://evil.example#x") == origin


@pytest.mark.parametrize(
    "origin",
    [
        "",
        "*",
        "null",
        "portal.example.com",
        "https://",
        "https://*.example.com",
        "https://portal.example.com/",
        "https://portal.example.com/login",
        "https://portal.example.com?",
        "https://portal.example.com\n",
        " https://portal.example.com",
        "https://Portal.example.com",
        "HTTPS://portal.example.com",
        "https://portal.example.com:443",
        "http://portal.example.com:80",
        "https://portal.example.com:0",
        "https://portal.example.com:08443",
        "https://portal.example.com:70000",
        "https://portal.example.com:",
        "https://portal.example.com.",
        "https://portal..example.com",
        "https://user@portal.example.com",
        "https://b\u00fccher.example",
        "https://127.1",
        "https://0x7f.0.0.1",
        "https://2130706433",
        "https://[0:0:0:0:0:0:0:1]",
        "https://[::ffff:7f00:1]",
        "https://[::1",
        "ftp://portal.example.com",
        "file:///etc/passwd",
        "blob:https://portal.example.com",
    ],
)
def test_a_website_written_another_way_is_refused(origin: str) -> None:
    assert not is_exact_origin(origin)


@pytest.mark.parametrize(
    ("url", "origin"),
    [
        (f"{SITE}/a/../b", SITE),
        (SITE, SITE),
        (f"{SITE}#x", SITE),
        ("https://user:pw@portal.example.com/", SITE),
        ("https://portal.example.com@evil.example/", "https://evil.example"),
        ("https://portal.example.com:x@evil.example/", "https://evil.example"),
        (
            "https://portal.example.com.evil.example/",
            "https://portal.example.com.evil.example",
        ),
        ("https://evil.example/?https://portal.example.com/", "https://evil.example"),
        ("https://sub.portal.example.com/", "https://sub.portal.example.com"),
        ("https://portal.example.com:8443/", "https://portal.example.com:8443"),
        ("http://portal.example.com/", "http://portal.example.com"),
        ("https://portal.example.com./", None),
        ("https://portal.example.com\\@evil.example/", None),
        ("", None),
        ("about:blank", None),
        ("about:srcdoc", None),
        ("data:text/html,https://portal.example.com/", None),
        (f"blob:{SITE}/1", None),
        (f"view-source:{SITE}/", None),
        ("chrome-error://chromewebdata/", None),
        ("file:///portal.example.com/", None),
    ],
)
def test_the_website_of_an_address(url: str, origin: str | None) -> None:
    assert page_origin(url) == origin


# --------------------------------------------------------------------------- rules


def test_without_the_setting_there_are_no_secrets() -> None:
    assert load_secret_folder({}) is None
    assert load_secret_folder({SECRETS_DIR_ENV: " "}) is None


def test_the_folder_offers_names_only(tmp_path: Path) -> None:
    folder = load_secret_folder({SECRETS_DIR_ENV: str(_write(tmp_path))})

    assert folder is not None
    assert folder.names == ["portal"]
    assert VALUE not in repr(folder)


def test_a_relative_folder_is_refused() -> None:
    with pytest.raises(SecretFolderError, match="absolute"):
        load_secret_folder({SECRETS_DIR_ENV: "secrets"})


def test_a_missing_folder_or_rules_file_stops_the_worker(tmp_path: Path) -> None:
    with pytest.raises(SecretFolderError, match="cannot be opened"):
        SecretFolder(tmp_path / "none")
    with pytest.raises(SecretFolderError, match=r"secrets\.json is missing"):
        SecretFolder(tmp_path)
    (tmp_path / "file").touch()
    with pytest.raises(SecretFolderError, match="not a folder"):
        SecretFolder(tmp_path / "file")


MARK = "made-up-marker-value"


@pytest.mark.parametrize(
    "content",
    [
        "",
        f'{{"version": 1, "secrets": {{"{MARK}',
        f'"{MARK}"',
        "[]",
        json.dumps({"version": 1}),
        json.dumps({"version": 1, "secrets": {}, MARK: 1}),
        json.dumps({"version": 2, "secrets": {}}),
        json.dumps({"version": True, "secrets": {}}),
        json.dumps({"version": 1, "secrets": [MARK]}),
        json.dumps({"version": 1, "secrets": {"portal": MARK}}),
        json.dumps({"version": 1, "secrets": {f"{MARK} ": _entry()}}),
        json.dumps({"version": 1, "secrets": {"portal": _entry(value=MARK)}}),
        json.dumps({"version": 1, "secrets": {"portal": _entry(**{MARK: 1})}}),
        '{"version": 1, "secrets": {}, "secrets": {}}',
        "[" * 100_000,
        "\ufeff" + json.dumps({"version": 1, "secrets": {}}),
        f'{{"version": {"9" * 5000}, "secrets": {{}}}}',
    ],
    ids=range(17),
)
def test_a_broken_file_stops_the_worker_without_quoting_it(
    tmp_path: Path, content: str
) -> None:
    (tmp_path / "secrets.json").write_text(content, encoding="utf-8")

    with pytest.raises(SecretFolderError) as raised:
        SecretFolder(tmp_path)

    # Not its frames: they hold the file, which is no secret if it is right.
    error = raised.value
    assert MARK not in str(error)
    assert error.__cause__ is None
    assert error.__context__ is None


def test_rules_that_are_not_utf8_stop_the_worker(tmp_path: Path) -> None:
    (tmp_path / "secrets.json").write_bytes('{"version": 1}'.encode("utf-16"))
    with pytest.raises(SecretFolderError, match="UTF-8"):
        SecretFolder(tmp_path)


@pytest.mark.parametrize("field", ["file", "workflows", "origins"])
def test_every_field_is_required(tmp_path: Path, field: str) -> None:
    entry = _entry()
    del entry[field]
    with pytest.raises(SecretFolderError, match="secret portal"):
        SecretFolder(_write(tmp_path, portal=entry))


@pytest.mark.parametrize(
    "changes",
    [
        {"workflows": []},
        {"workflows": WORKFLOW},
        {"workflows": ["*"]},
        {"workflows": ["invoice_*"]},
        {"workflows": [" invoice_extraction"]},
        {"workflows": [""]},
        {"workflows": [1]},
        {"origins": []},
        {"origins": SITE},
        {"origins": [SITE, "https://*.example.com"]},
        {"origins": [None]},
    ],
)
def test_workflows_and_websites_must_be_exact(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    with pytest.raises(SecretFolderError, match="secret portal"):
        SecretFolder(_write(tmp_path, portal=_entry(**changes)))


@pytest.mark.parametrize(
    "file",
    [
        "",
        ".",
        "..",
        "../outside",
        "..\\outside",
        "sub/portal",
        "/etc/passwd",
        "C:\\portal",
        "C:portal",
        "portal:stream",
        "portal\0",
        "portal\n",
        "portal.",
        "portal ",
        ".hidden",
        "CON",
        "nul.txt",
        "com1",
        "secrets.json",
        "SECRETS.JSON",
        "p\u00f6rtal",
        "a" * 256,
        7,
    ],
)
def test_a_file_name_cannot_leave_the_folder(tmp_path: Path, file: Any) -> None:
    with pytest.raises(SecretFolderError, match="plain file name"):
        SecretFolder(_write(tmp_path, portal=_entry(file=file)))


@pytest.mark.parametrize(
    "name", ["", "Portal", "../portal", "a b", "-a", "a" * 101, "a\n"]
)
def test_a_secret_has_a_plain_name(tmp_path: Path, name: str) -> None:
    with pytest.raises(SecretFolderError, match="name of entry 2"):
        SecretFolder(_write(tmp_path, None, **{"portal": _entry(), name: _entry()}))


def test_the_number_of_secrets_is_limited(tmp_path: Path) -> None:
    entries = {f"secret-{number}": _entry() for number in range(200)}
    assert len(SecretFolder(_write(tmp_path, None, **entries)).names) == 200
    with pytest.raises(SecretFolderError, match="more than 200"):
        SecretFolder(_write(tmp_path, None, **entries, one_more=_entry()))


def test_an_http_website_and_a_missing_file_are_warned_about(tmp_path: Path) -> None:
    folder = SecretFolder(
        _write(
            tmp_path,
            plain=_entry(origins=["http://portal.example.com", SITE]),
            absent=_entry(file="absent"),
        )
    )

    found = [w for w in folder.warnings() if not w.startswith("every user")]
    assert len(found) == 2
    assert "secret absent has no usable file" in found[0]
    assert "secret plain may be typed on an http website" in found[1]


# --------------------------------------------------------------------- the values


@pytest.mark.parametrize(
    ("content", "value"),
    [
        (VALUE.encode(), VALUE),
        (b"abc\n", "abc"),
        (b"abc\r\n", "abc"),
        (b"abc\n\n", "abc\n"),
        (b"abc\r\n\r\n", "abc\r\n"),
        (b"abc\r", "abc\r"),
        (b" abc \t", " abc \t"),
        (b"a\r\nb", "a\r\nb"),
        (b"a\x1ab", "a\x1ab"),
        (b"x" * 8192 + b"\r\n", "x" * 8192),
    ],
)
def test_a_value_is_the_file_without_one_line_break(
    tmp_path: Path, content: bytes, value: str
) -> None:
    assert _held(_open(_write(tmp_path, content))) == value


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        (b"", "is empty"),
        (b"\n", "is empty"),
        (b"\r\n", "is empty"),
        (b"x" * 8193, "is too large"),
        (b"x" * 100_000, "is too large"),
        ("\u00e9".encode() * 4097, "is too large"),
        (b"made-up\xff-value", "not UTF-8"),
        ("made-up-value".encode("utf-16"), "not UTF-8"),
        ("made-up-value".encode("utf-16-le"), "not UTF-8"),
        (b"made-up\0-value", "not UTF-8"),
        (b"\xef\xbb\xbfmade-up-value", "byte order mark"),
    ],
    ids=range(11),
)
def test_a_file_that_is_no_value_is_refused_without_quoting_it(
    tmp_path: Path, content: bytes, problem: str
) -> None:
    with pytest.raises(SecretUnavailableError, match=problem) as raised:
        _open(_write(tmp_path, content))

    assert raised.value.code == "SECRET_UNAVAILABLE"
    assert raised.value.__context__ is None
    text = _everything(raised.value)
    assert "made-up" not in text
    assert "xxxx" not in text


def test_a_missing_file_is_named_by_the_workflows_own_field(tmp_path: Path) -> None:
    folder = SecretFolder(_write(tmp_path))
    (tmp_path / "portal").unlink()

    with pytest.raises(SecretUnavailableError) as raised:
        _open(folder)

    assert str(raised.value) == "secret 'password': its file is missing"


def test_a_folder_in_place_of_a_file_is_refused(tmp_path: Path) -> None:
    folder = SecretFolder(_write(tmp_path))
    (tmp_path / "portal").unlink()
    (tmp_path / "portal").mkdir()
    with pytest.raises(SecretUnavailableError):
        _open(folder)


@pytest.mark.skipif(sys.platform == "win32", reason="named pipes are POSIX's")
def test_a_named_pipe_does_not_hang_the_worker(tmp_path: Path) -> None:
    folder = SecretFolder(_write(tmp_path))
    (tmp_path / "portal").unlink()
    if sys.platform != "win32":
        os.mkfifo(tmp_path / "portal")
    with pytest.raises(SecretUnavailableError, match="not an ordinary file"):
        _open(folder)


def test_a_new_value_needs_no_restart(tmp_path: Path) -> None:
    folder = SecretFolder(_write(tmp_path))
    first = _open(folder)
    (tmp_path / "new").write_bytes(b"another-made-up-value")
    os.replace(tmp_path / "new", tmp_path / "portal")

    assert _held(_open(folder)) == "another-made-up-value"
    assert _held(first) == VALUE  # the run that has begun keeps, and removes, its own


def test_a_new_rule_needs_a_restart(tmp_path: Path) -> None:
    folder = SecretFolder(_write(tmp_path))
    _write(tmp_path, portal=_entry(workflows=["another"]))
    _open(folder)
    with pytest.raises(SecretNotAllowedError):
        _open(tmp_path)


def test_a_file_that_changes_while_it_is_read_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = SecretFolder(_write(tmp_path))
    real = os.fstat
    calls: list[int] = []

    def fstat(descriptor: int) -> os.stat_result:
        found = real(descriptor)
        calls.append(descriptor)
        if len(calls) == 1:  # after the first look, before the content is read
            with (tmp_path / "portal").open("ab") as file:
                file.write(b"-more")
        return found

    monkeypatch.setattr(job_secrets.os, "fstat", fstat)
    with pytest.raises(SecretUnavailableError, match="was being changed") as raised:
        _open(folder)
    monkeypatch.undo()
    _assert_silent(raised.value)


# ----------------------------------------------------------- links and permissions


def test_a_link_out_of_the_folder_is_refused(tmp_path: Path) -> None:
    folder, outside = tmp_path / "secrets", tmp_path / "outside"
    folder.mkdir()
    outside.write_bytes(b"made-up-outside")
    loaded = SecretFolder(_write(folder))
    (folder / "portal").unlink()
    _link(folder / "portal", outside)

    with pytest.raises(SecretUnavailableError, match="leads out of the folder"):
        _open(loaded)


def test_a_folder_whose_name_only_begins_the_same_is_outside(tmp_path: Path) -> None:
    folder, other = tmp_path / "secrets", tmp_path / "secrets-old"
    folder.mkdir()
    other.mkdir()
    (other / "portal").write_bytes(b"made-up-outside")
    loaded = SecretFolder(_write(folder))
    (folder / "portal").unlink()
    _link(folder / "portal", "../secrets-old/portal")

    with pytest.raises(SecretUnavailableError, match="leads out of the folder"):
        _open(loaded)


def test_links_inside_the_folder_work_as_kubernetes_makes_them(tmp_path: Path) -> None:
    """``portal -> ..data/portal`` and ``..data -> ..2026``, swapped on a change."""
    folder = tmp_path / "secrets"
    folder.mkdir()
    for name, value in (("..1", b"made-up-first"), ("..2", b"made-up-second")):
        (folder / name).mkdir()
        _write(folder / name, value)
    _link(folder / "..data", "..1", folder=True)
    _link(folder / "portal", "..data/portal")
    _link(folder / "secrets.json", "..data/secrets.json")
    loaded = SecretFolder(folder)
    assert _held(_open(loaded)) == "made-up-first"

    (folder / "..data").unlink()
    _link(folder / "..data", "..2", folder=True)
    assert _held(_open(loaded)) == "made-up-second"


posix = pytest.mark.skipif(sys.platform == "win32", reason="file modes are POSIX's")


@posix
def test_a_value_that_everyone_can_change_is_refused(tmp_path: Path) -> None:
    folder = SecretFolder(_write(tmp_path))
    (tmp_path / "portal").chmod(0o602)
    with pytest.raises(SecretUnavailableError, match="can be changed by every user"):
        _open(folder)


@posix
def test_rules_that_everyone_can_change_stop_the_worker(tmp_path: Path) -> None:
    folder = tmp_path / "secrets"
    folder.mkdir()
    _write(folder)
    (folder / "secrets.json").chmod(0o666)
    with pytest.raises(SecretFolderError, match="can be changed by every user"):
        SecretFolder(folder)
    (folder / "secrets.json").chmod(0o600)

    folder.chmod(0o777)
    with pytest.raises(SecretFolderError, match="every user of this machine"):
        SecretFolder(folder)
    folder.chmod(0o1777)  # sticky: others cannot replace these files
    SecretFolder(folder)


@posix
def test_the_modes_of_a_read_only_mount_do_not_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "secrets"
    folder.mkdir()
    _write(folder)
    for path in (folder / "portal", folder / "secrets.json", folder):
        path.chmod(0o777)
    with pytest.raises(SecretFolderError):
        SecretFolder(folder)

    mount = SimpleNamespace(f_flag=1)  # ST_RDONLY

    def statvfs(path: Path) -> SimpleNamespace:
        del path
        return mount

    monkeypatch.setattr(job_secrets.os, "statvfs", statvfs)
    loaded = SecretFolder(folder)
    assert loaded.warnings() == []
    assert _held(_open(loaded)) == VALUE


@posix
def test_a_value_that_everyone_can_read_is_warned_about(tmp_path: Path) -> None:
    folder = SecretFolder(_write(tmp_path))
    (tmp_path / "portal").chmod(0o640)
    assert folder.warnings() == []
    (tmp_path / "portal").chmod(0o644)
    assert folder.warnings() == ["every user of this machine can read secret portal"]
    _open(folder)


# ------------------------------------------------------------------ who may use it


def _refused_unread(
    monkeypatch: pytest.MonkeyPatch, folder: SecretFolder, *arguments: Any
) -> SecretNotAllowedError:
    def read(*_: Any) -> bytes:
        raise AssertionError("a file was read")

    monkeypatch.setattr(job_secrets, "_read", read)
    with pytest.raises(SecretNotAllowedError) as raised:
        open_job_secrets(folder, *arguments)
    assert raised.value.code == "SECRET_NOT_ALLOWED"
    return raised.value


@pytest.mark.parametrize("workflow", ["demo_extraction", "invoice", f"{WORKFLOW} "])
def test_a_secret_is_refused_to_another_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workflow: str
) -> None:
    folder = SecretFolder(_write(tmp_path))
    _refused_unread(monkeypatch, folder, workflow, {"password"}, {"password": "portal"})


@pytest.mark.parametrize(
    ("declared", "references"),
    [
        (set[str](), {"password": "portal"}),
        ({"password"}, {}),
        ({"password"}, {"password": "portal", "made-up-extra": "portal"}),
        ({"password", "user"}, {"password": "portal"}),
        ({"password"}, {"made-up-extra": "portal"}),
    ],
)
def test_the_job_names_exactly_what_the_workflow_declares(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    declared: set[str],
    references: dict[str, str],
) -> None:
    folder = SecretFolder(_write(tmp_path))
    error = _refused_unread(monkeypatch, folder, WORKFLOW, declared, references)
    assert "made-up-extra" not in str(error)


def test_one_secret_that_is_not_allowed_stops_all_before_a_file_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = SecretFolder(
        _write(tmp_path, portal=_entry(), other=_entry(workflows=["another"]))
    )
    references = {"password": "portal", "user": "other"}
    _refused_unread(monkeypatch, folder, WORKFLOW, {"password", "user"}, references)


def test_a_secret_this_worker_does_not_have_is_unavailable(tmp_path: Path) -> None:
    folder = SecretFolder(_write(tmp_path))
    for held in (None, folder):
        with pytest.raises(SecretUnavailableError) as raised:
            open_job_secrets(held, WORKFLOW, {"password"}, {"password": "made-up"})
        assert "made-up" not in str(raised.value)


def test_a_workflow_without_secrets_needs_no_folder() -> None:
    secrets = open_job_secrets(None, "demo_extraction", (), {})
    assert secrets.clean({"a": "b"}) == {"a": "b"}


# ---------------------------------------------------------------- keeping it out


def test_a_secret_does_not_show_and_cannot_be_copied() -> None:
    secrets = _secrets()
    secret = secrets._secrets["password"]
    assert repr(secrets) == "<JobSecrets ['password']>"
    for text in (
        str(secret),
        repr(secret),
        f"{secret}",
        repr(vars(secrets)["_secrets"]),
    ):
        assert VALUE not in text
    for store in (pickle.dumps, copy.copy, copy.deepcopy):
        with pytest.raises(TypeError, match="cannot be copied"):
            cast(Callable[[Any], Any], store)(secret)


def test_values_are_removed_from_nested_results() -> None:
    result = {
        "text": f"signed in with {VALUE}, twice {VALUE}!",
        "list": [VALUE, {"deep": [f"x{VALUE}x"]}, ("a", VALUE)],
        VALUE: "as a name",
        "other": [1, 2.5, True, None, "kept"],
    }

    assert _secrets().clean(result) == {
        "text": f"signed in with {REDACTED}, twice {REDACTED}!",
        "list": [REDACTED, {"deep": [f"x{REDACTED}x"]}, ["a", REDACTED]],
        REDACTED: "as a name",
        "other": [1, 2.5, True, None, "kept"],
    }
    assert VALUE in result["text"]  # a copy


@pytest.mark.parametrize(
    "form",
    [
        json.dumps(VALUE),
        json.dumps(VALUE, ensure_ascii=False),
        quote(VALUE),
        quote(VALUE, safe=""),
        quote_plus(VALUE),
    ],
)
def test_escaped_copies_are_removed(form: str) -> None:
    cleaned = _secrets().clean(f"a={form}&b=1")
    assert "made-up" not in cleaned
    assert cleaned.startswith("a=")
    assert cleaned.endswith("&b=1")


def test_javascripts_encoding_and_a_text_areas_lines_are_found() -> None:
    assert _secrets("it's (made) up*").clean("it's%20(made)%20up*") == REDACTED
    assert _secrets("line one\r\nline two").clean("line one\nline two") == REDACTED


def test_a_short_value_is_removed_only_as_the_whole_text() -> None:
    secrets = _secrets("1234567")
    data = {
        "pin": "1234567",
        "spaced": " 1234567\n",
        "amount": "12345678",
        "n": 1234567,
    }
    assert secrets.clean(data) == {
        "pin": REDACTED,
        "spaced": REDACTED,
        "amount": "12345678",
        "n": 1234567,
    }
    assert _secrets("12345678").clean(["a 12345678 b", 12345678]) == [
        f"a {REDACTED} b",
        REDACTED,
    ]


@pytest.mark.parametrize("value", ["1234 ", " 1234", "1234\n", "1234\r\n", " 1234\t"])
def test_a_short_value_with_space_at_its_edge_is_removed(value: str) -> None:
    """Such as a PIN in a file saved with one line break too many."""
    copies = [value, "1234", f" {value}\n"]
    assert _secrets(value).clean(copies) == [REDACTED] * 3
    assert _secrets(value).clean(["", " ", "12345"]) == ["", " ", "12345"]


def test_a_value_of_spaces_removes_no_empty_text() -> None:
    assert _secrets("  ").clean(["  ", "", " a "]) == [REDACTED, "", " a "]


def test_a_value_inside_another_and_inside_the_replacement() -> None:
    both = JobSecrets(
        {
            "a": job_secrets._Secret("made-up-value", frozenset()),
            "b": job_secrets._Secret("made-up-value-longer", frozenset()),
            "c": job_secrets._Secret("redacted", frozenset()),
        }
    )
    assert both.clean("made-up-value-longer made-up-value redacted") == (
        f"{REDACTED} {REDACTED} {REDACTED}"
    )


def test_field_names_that_become_equal_lose_no_field() -> None:
    cleaned = _secrets().clean({VALUE: 1, quote(VALUE): 2})
    assert cleaned == {REDACTED: 1, f"{REDACTED}-2": 2}


@pytest.mark.parametrize("data", [b"made-up", object(), {1: "a"}, {"a": {"b"}}])
def test_what_is_not_json_is_not_passed_on(data: Any) -> None:
    with pytest.raises(TypeError):
        _secrets().clean(data)


# -------------------------------------------------------------- typing, with fakes


class FakeElement:
    """A field that records what the script was given, and answers as told."""

    def __init__(
        self,
        url: str | None = f"{SITE}/login",
        *,
        answer: Any = "filled",
        error: Exception | None = None,
    ) -> None:
        self.url = url
        self.answer = answer
        self.error = error
        self.received: list[Any] = []

    async def element_handle(self, **_: Any) -> FakeElement:
        return self

    async def wait_for_element_state(self, state: str, **_: Any) -> None:
        del state

    async def owner_frame(self) -> Any:
        return None if self.url is None else SimpleNamespace(url=self.url)

    async def evaluate(self, script: str, argument: Any) -> Any:
        assert VALUE not in script
        self.received.append(argument)
        if self.error is not None:
            raise self.error
        return self.answer


def _fill(secrets: JobSecrets, field: Any, **options: Any) -> None:
    asyncio.run(secrets.fill(cast(Locator, field), "password", **options))


def test_a_value_is_typed_on_a_listed_website() -> None:
    field, secrets = FakeElement(), _secrets()
    _fill(secrets, field)
    assert field.received == [[VALUE, SITE]]
    assert secrets.fields == [field]


@pytest.mark.parametrize(
    "url",
    [
        None,
        "about:blank",
        "about:srcdoc",
        "http://portal.example.com/",
        "https://portal.example.com:8443/",
        "https://sub.portal.example.com/",
        "https://example.com/",
        "https://portal.example.com.evil.example/",
        "https://portal.example.com@evil.example/",
    ],
)
def test_a_value_is_typed_on_no_other_website(url: str | None) -> None:
    field = FakeElement(url)
    with pytest.raises(SecretNotAllowedError) as raised:
        _fill(_secrets(), field)
    assert field.received == []
    assert "example" not in str(raised.value)  # nor is the address named
    _assert_silent(raised.value)


def test_a_field_name_that_was_not_declared_is_refused() -> None:
    field = FakeElement()
    with pytest.raises(SecretNotAllowedError):
        asyncio.run(_secrets().fill(cast(Locator, field), "other"))
    assert field.received == []


@pytest.mark.parametrize(
    "error",
    [
        PlaywrightError(f"ElementHandle.evaluate: Error: {VALUE}"),
        PlaywrightTimeoutError(f"ElementHandle.evaluate: Timeout {VALUE}"),
        RuntimeError(VALUE),
    ],
    ids=["error", "timeout", "other"],
)
def test_the_error_of_a_failed_fill_has_no_value(error: Exception) -> None:
    field, secrets = FakeElement(error=error), _secrets()
    with pytest.raises(WorkflowExecutionError) as raised:
        _fill(secrets, field)
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    _assert_silent(raised.value)
    assert secrets.fields == [field]  # part of it may be there: mask it


@pytest.mark.parametrize("answer", ["kind", "changed", "altered", VALUE, None, [VALUE]])
def test_any_other_answer_of_the_page_is_an_error(answer: Any) -> None:
    """The page can make the script answer anything, the value included."""
    with pytest.raises(WorkflowExecutionError) as raised:
        _fill(_secrets(), FakeElement(answer=answer))
    _assert_silent(raised.value)


def test_a_page_that_never_answers_is_given_up() -> None:
    class Hanging(FakeElement):
        async def owner_frame(self) -> Any:
            await asyncio.Event().wait()

    field = Hanging()
    with pytest.raises(WorkflowExecutionError, match="in time"):
        _fill(_secrets(), field, timeout_seconds=0.05)
    assert field.received == []


# --------------------------------------------------------- typing, with a browser


_POLICY = "default-src 'none'; require-trusted-types-for 'script'; trusted-types 'none'"

# What React does: a property of its own on the element remembers the last value it was
# given, and an event with that same value is not reported as a change.
_REACT = """<input id=p type=password><script>
const native = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value");
let known = "";
window.changes = [];
Object.defineProperty(p, "value", {
  configurable: true,
  get() { return native.get.call(this) },
  set(value) { known = value; native.set.call(this, value) },
});
document.addEventListener("input", event => {
  if (event.target.value === known) return;
  known = event.target.value;
  changes.push(known);
});
document.addEventListener("change", () => changes.push("change event"));
</script>"""


class _Site(BaseHTTPRequestHandler):
    """``/login`` has a field. Others put that of another site in a frame."""

    def do_GET(self) -> None:
        other = cast(Any, self.server).other
        page = {
            "/login": "<input id=p type=password>",
            "/readonly": "<input id=p type=password readonly>",
            "/two": "<input class=p><input class=p>",
            "/frame": f"<iframe id=f src='{other}/login'></iframe>",
            "/srcdoc": "<iframe id=f srcdoc='<input id=p>'></iframe>",
            "/csp": "<input id=p type=password>",
            "/kinds": "<textarea id=area>old</textarea><input id=old value=old>"
            "<input id=short maxlength=5><input id=box type=checkbox>"
            "<input id=mail type=email><div id=edit contenteditable>x</div>",
            "/disabled": "<fieldset disabled><input id=p></fieldset>",
            "/late": "<input id=p readonly><script>"
            "setTimeout(() => { p.readOnly = false }, 300)</script>",
            "/locks": "<input id=p onfocus='this.readOnly = true'>",
            "/react": _REACT,
            "/throws": "<input id=p><script>Object.defineProperty("
            "HTMLInputElement.prototype, 'value', {configurable: true, get() { return ''"
            " }, set(v) { throw new Error('took ' + v) }})</script>",
            "/thief": f"<input id=p type=password><iframe src='{other}/steal'></iframe>",
            "/steal": "<input id=s><script>setInterval(() => s.focus(), 0)</script>",
        }.get(self.path)
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", f"{other}/login")
        else:
            self.send_response(200 if page else 404)
            self.send_header("Content-Type", "text/html")
        if self.path == "/csp":
            self.send_header("Content-Security-Policy", _POLICY)
        self.end_headers()
        self.wfile.write((page or "").encode())

    def log_message(self, format: str, *args: Any) -> None:
        del format, args


@pytest.fixture
def sites() -> Iterator[tuple[str, str]]:
    """The addresses of two sites, each other's "other" site."""
    servers = [ThreadingHTTPServer(("127.0.0.1", 0), _Site) for _ in range(2)]
    first, second = (f"http://127.0.0.1:{server.server_port}" for server in servers)
    for server, other in zip(servers, (second, first), strict=True):
        cast(Any, server).other = other
        threading.Thread(target=server.serve_forever, daemon=True).start()
    yield first, second
    for server in servers:
        server.shutdown()
        server.server_close()


def _in_browser(test: Callable[[Page], Awaitable[None]]) -> None:
    async def run() -> None:
        async with async_playwright() as playwright:
            if not Path(playwright.chromium.executable_path).exists():
                if os.environ.get("CI") == "true":
                    pytest.fail("Chromium must be installed in CI before the tests run")
                pytest.skip("run `pnpm run browsers:install` to run this test")
            browser = await playwright.chromium.launch()
            try:
                await test(await browser.new_page())
            finally:
                await browser.close()

    asyncio.run(asyncio.wait_for(run(), 90))


def test_a_value_is_typed_into_a_real_page_and_frame(sites: tuple[str, str]) -> None:
    first, second = sites

    async def check(page: Page) -> None:
        await page.goto(f"{first}/login")
        await _secrets(VALUE, first).fill(page.locator("#p"), "password")
        assert await page.locator("#p").input_value() == VALUE

        await page.goto(f"{first}/frame")
        field = page.frame_locator("#f").locator("#p")
        await _secrets(VALUE, second).fill(field, "password")
        assert await field.input_value() == VALUE

    _in_browser(check)


def test_nothing_is_typed_on_another_origin(sites: tuple[str, str]) -> None:
    """A redirect, a frame of another site in a listed page, and a frame without an
    address of its own."""
    first, _ = sites

    async def check(page: Page) -> None:
        for path in ("/redirect", "/frame", "/srcdoc"):
            await page.goto(f"{first}{path}")
            scope = page if path == "/redirect" else page.frame_locator("#f")
            field = scope.locator("#p")
            with pytest.raises(SecretNotAllowedError):
                await _secrets(VALUE, first).fill(field, "password")
            assert await field.input_value() == ""

    _in_browser(check)


def test_a_navigation_after_the_check_types_nothing(sites: tuple[str, str]) -> None:
    first, second = sites

    async def check(page: Page) -> None:
        await page.goto(f"{first}/login")
        real = await page.locator("#p").element_handle()

        class Outrun:
            """The page goes on right after its address was asked for."""

            async def element_handle(self, **_: Any) -> Any:
                return self

            async def owner_frame(self) -> Any:
                frame = await real.owner_frame()
                assert frame is not None
                url = frame.url
                await page.goto(f"{second}/login")
                return SimpleNamespace(url=url)

            async def wait_for_element_state(self, state: Any, **_: Any) -> None:
                await real.wait_for_element_state(state)

            async def evaluate(self, script: str, argument: Any) -> Any:
                return await real.evaluate(script, argument)

        with pytest.raises(WorkflowExecutionError) as raised:
            field = cast(Locator, Outrun())
            await _secrets(VALUE, first).fill(field, "password", timeout_seconds=5)
        _assert_silent(raised.value)
        assert await page.locator("#p").input_value() == ""

    _in_browser(check)


def test_the_document_itself_must_be_the_checked_one(sites: tuple[str, str]) -> None:
    """The script asks again, should Playwright ever name an address that is not the
    field's own."""
    first, second = sites

    async def check(page: Page) -> None:
        await page.goto(f"{second}/login")
        element = await page.locator("#p").element_handle()
        assert await job_secrets._set_field(element, VALUE, first) == "changed"
        assert await page.locator("#p").input_value() == ""
        assert await job_secrets._set_field(element, VALUE, second) == "filled"

    _in_browser(check)


def test_real_browser_errors_do_not_quote_the_value(sites: tuple[str, str]) -> None:
    first, _ = sites

    async def check(page: Page) -> None:
        for path, selector in (
            ("/readonly", "#p"),
            ("/disabled", "#p"),
            ("/two", ".p"),
            ("/login", "#no"),
            ("/throws", "#p"),
            ("/locks", "#p"),
        ):
            await page.goto(f"{first}{path}")
            with pytest.raises(WorkflowExecutionError) as raised:
                field = page.locator(selector)
                await _secrets(VALUE, first).fill(field, "password", timeout_seconds=1)
            _assert_silent(raised.value)
            assert raised.value.__context__ is None

    _in_browser(check)


def test_a_frame_that_takes_the_focus_never_gets_the_value(
    sites: tuple[str, str],
) -> None:
    """With Playwright's ``fill`` it got it in 151 of 200 tries (Windows, 2026-12-24)."""
    first, _ = sites

    async def check(page: Page) -> None:
        for _attempt in range(30):
            await page.goto(f"{first}/thief")
            thief = page.frames[1]
            await thief.wait_for_load_state()
            await _secrets(VALUE, first).fill(page.locator("#p"), "password")
            assert await page.locator("#p").input_value() == VALUE
            assert await thief.locator("#s").input_value() == ""

    _in_browser(check)


def test_a_page_built_with_react_notices_the_value(sites: tuple[str, str]) -> None:
    first, _ = sites

    async def check(page: Page) -> None:
        await page.goto(f"{first}/react")
        await _secrets(VALUE, first).fill(page.locator("#p"), "password")
        assert await page.evaluate("changes") == [VALUE, "change event"]

    _in_browser(check)


def test_a_strict_content_policy_does_not_stop_it(sites: tuple[str, str]) -> None:
    first, _ = sites

    async def check(page: Page) -> None:
        await page.goto(f"{first}/csp")
        await _secrets(VALUE, first).fill(page.locator("#p"), "password")
        assert await page.locator("#p").input_value() == VALUE

    _in_browser(check)


def test_a_field_gets_the_whole_value_or_none_of_it(sites: tuple[str, str]) -> None:
    first, _ = sites
    lines = "made-up one\r\nmade-up two"

    async def fill(page: Page, selector: str, value: str) -> str | None:
        try:
            await _secrets(value, first).fill(page.locator(selector), "password")
        except WorkflowExecutionError as error:
            _assert_silent(error, value)
            return str(error).partition(": ")[2]
        return None

    async def check(page: Page) -> None:
        await page.goto(f"{first}/kinds")
        assert await fill(page, "#area", lines) is None
        assert await page.locator("#area").input_value() == lines.replace("\r", "")
        assert await fill(page, "#old", VALUE) is None
        assert await page.locator("#old").input_value() == VALUE

        altered = "the field cannot hold the value unchanged"
        assert await fill(page, "#old", lines) == altered  # a line has no line break
        assert await page.locator("#old").input_value() == VALUE
        assert await fill(page, "#short", "made-up") == altered
        assert await page.locator("#short").input_value() == ""
        assert await fill(page, "#mail", " made-up@example.com ") == altered
        for selector in ("#box", "#edit"):
            assert await fill(page, selector, VALUE) is not None
        assert await page.locator("#edit").inner_text() == "x"

        await page.goto(f"{first}/late")  # waits until it can be edited
        assert await fill(page, "#p", VALUE) is None
        assert await page.locator("#p").input_value() == VALUE

    _in_browser(check)
