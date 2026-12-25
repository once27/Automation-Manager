"""The client for the OpenID provider, against a fake one (Phase 11, slice 13b)."""

import hashlib
import hmac
import logging
import socket
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from browserfleet_api.login import provider as provider_module
from browserfleet_api.login.errors import (
    LoginBusy,
    LoginError,
    LoginFailed,
    ProviderUnavailable,
)
from browserfleet_api.login.id_token import (
    CLOCK_TOLERANCE_SECONDS,
    UnknownKey,
    verify_id_token,
)
from browserfleet_api.login.provider import (
    KEEP_FAILURE_SECONDS,
    KEEP_SECONDS,
    MAX_ANSWER_BYTES,
    MAX_CALLS,
    NEW_KEYS_SECONDS,
    ProviderClient,
    read_metadata,
)
from joserfc.jwk import RSAKey
from login_provider_support import (
    CLIENT_ID,
    CLIENT_SECRET,
    DISCOVERY,
    EMAIL,
    REDIRECT_URI,
    SUBJECT,
    Clock,
    FakeProvider,
    encode,
    fake_provider,
    forge,
    log_in,
    public,
    send_json,
    settings_for,
    signing_key,
)

NONCE = "n" * 43
ISSUER = "https://login.example.com"


@pytest.fixture
def provider() -> Iterator[FakeProvider]:
    with fake_provider() as running:
        yield running


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(provider: FakeProvider, clock: Clock) -> ProviderClient:
    return ProviderClient(settings_for(provider.issuer), monotonic=clock)


def refused(client: ProviderClient, provider: FakeProvider) -> str:
    with pytest.raises(LoginFailed) as caught:
        log_in(client, provider)
    return caught.value.reason


# ----------------------------------------------------------------- a login that works


def test_a_login_gives_the_person(
    client: ProviderClient, provider: FakeProvider
) -> None:
    provider.claims = {"groups": ["bf-operators", "all"], "name": "Zq Person"}

    person = log_in(client, provider)

    assert (person.issuer, person.subject) == (provider.issuer, SUBJECT)
    assert person.groups == ("bf-operators", "all")
    assert not person.groups_left_out
    assert (person.email, person.name) == (EMAIL, "Zq Person")


def test_each_start_has_its_own_secrets(client: ProviderClient) -> None:
    first, second = client.start(), client.start()

    values = [
        value
        for start in (first, second)
        for value in (start.state, start.nonce, start.code_verifier)
    ]
    assert len(set(values)) == 6
    assert all(len(value) == 43 for value in values)
    assert first.code_verifier not in first.url


def test_the_browser_is_sent_with_everything_the_provider_must_return_or_check(
    client: ProviderClient, provider: FakeProvider
) -> None:
    begun = client.start()

    challenge = hashlib.sha256(begun.code_verifier.encode()).digest()
    assert parse_qs(urlsplit(begun.url).query) == {
        "response_type": ["code"],
        "client_id": [CLIENT_ID],
        "redirect_uri": [REDIRECT_URI],
        "scope": ["openid profile email"],
        "state": [begun.state],
        "nonce": [begun.nonce],
        "code_challenge": [encode(challenge)],
        "code_challenge_method": ["S256"],
    }


@pytest.mark.parametrize("method", ["client_secret_basic", "client_secret_post"])
def test_the_client_logs_in_as_the_provider_wants(
    client: ProviderClient, provider: FakeProvider, method: str
) -> None:
    provider.discovery["token_endpoint_auth_methods_supported"] = [method]

    assert log_in(client, provider).subject == SUBJECT


@pytest.mark.parametrize(
    ("algorithm", "kind"), [("RS256", "RSA"), ("PS256", "RSA"), ("ES256", "EC")]
)
def test_each_allowed_algorithm_works(
    client: ProviderClient, provider: FakeProvider, algorithm: str, kind: str
) -> None:
    provider.key = signing_key("other", kind)
    provider.algorithm = algorithm
    # A private part does not belong there. It is left alone, so it does no harm.
    provider.listed = [public(provider.key, d="AQAB")]
    provider.claims = {"at_hash": half_hash("zqaccess"), "azp": CLIENT_ID}

    assert log_in(client, provider).subject == SUBJECT


def half_hash(value: str) -> str:
    return encode(hashlib.sha256(value.encode()).digest()[:16])


# ---------------------------------------------------------------------- the ID token

NOW = int(time.time())
BAD_CLAIMS: list[tuple[str, dict[str, Any]]] = [
    ("claim_iss", {"iss": "https://other.example.com"}),
    ("claim_iss", {"iss": [ISSUER]}),
    ("claim_iss", {"iss": None}),
    ("claim_aud", {"aud": "other"}),
    ("claim_aud", {"aud": None}),
    ("claim_aud", {"aud": []}),
    ("claim_aud", {"aud": [CLIENT_ID, "other"], "azp": CLIENT_ID}),
    ("claim_azp", {"azp": "other"}),
    ("claim_azp", {"azp": ""}),
    ("claim_azp", {"azp": [CLIENT_ID]}),
    ("claim_nonce", {"nonce": None}),
    ("claim_nonce", {"nonce": "zqother"}),
    ("claim_nonce", {"nonce": ""}),
    ("claim_sub", {"sub": None}),
    ("claim_sub", {"sub": ""}),
    ("claim_sub", {"sub": "   "}),
    ("claim_sub", {"sub": 7}),
    ("claim_sub", {"sub": "a\u0000b"}),
    ("claim_sub", {"sub": "caf\u00e9"}),
    ("claim_sub", {"sub": "x" * 256}),
    ("claim_exp", {"exp": None}),
    ("claim_exp", {"exp": str(NOW + 900)}),
    ("claim_exp", {"exp": float("nan")}),
    ("claim_iat", {"iat": None}),
    ("claim_iat", {"iat": NOW + 3600}),
    ("claim_nbf", {"nbf": NOW + 3600}),
    ("claim_at_hash", {"at_hash": half_hash("zqother")}),
    ("claim_at_hash", {"at_hash": ""}),
    ("claim_other", {"amr": "pwd"}),
]


@pytest.mark.parametrize(("reason", "claims"), BAD_CLAIMS)
def test_a_bad_token_is_refused(
    client: ProviderClient,
    provider: FakeProvider,
    reason: str,
    claims: dict[str, Any],
) -> None:
    provider.claims = claims

    assert refused(client, provider) == reason


def test_the_longest_subject_is_accepted(
    client: ProviderClient, provider: FakeProvider
) -> None:
    provider.claims = {"sub": "x" * 255}

    assert log_in(client, provider).subject == "x" * 255


def test_a_hash_without_an_access_token_is_refused(
    client: ProviderClient, provider: FakeProvider
) -> None:
    provider.claims = {"at_hash": half_hash("zqaccess")}
    provider.token_answer = {"access_token": None}

    assert refused(client, provider) == "claim_at_hash"


def test_an_access_token_that_is_no_text_matches_no_hash(
    client: ProviderClient, provider: FakeProvider
) -> None:
    """The library would hash the number as if it were text."""
    provider.claims = {"at_hash": half_hash("7")}
    provider.token_answer = {"access_token": 7}

    assert refused(client, provider) == "claim_at_hash"


@pytest.mark.parametrize("ago", [30, 90])
def test_the_clocks_may_differ_by_a_minute(
    client: ProviderClient, provider: FakeProvider, ago: int
) -> None:
    now = int(time.time())
    assert 30 < CLOCK_TOLERANCE_SECONDS < 90
    provider.claims = {"iat": now - 400, "exp": now - ago}

    if ago < CLOCK_TOLERANCE_SECONDS:
        assert log_in(client, provider).subject == SUBJECT
    else:
        assert refused(client, provider) == "claim_exp"


def test_an_unsigned_token_is_refused(
    client: ProviderClient, provider: FakeProvider
) -> None:
    provider.token = lambda header, claims: forge(
        {**header, "alg": "none"}, claims, lambda _: b""
    )

    assert refused(client, provider) == "algorithm"


def test_no_shared_secret_or_public_key_signs_a_token(
    client: ProviderClient, provider: FakeProvider
) -> None:
    for secret in (CLIENT_SECRET.encode(), provider.key.as_pem(private=False), b""):

        def sign(body: bytes, secret: bytes = secret) -> bytes:
            return hmac.new(secret, body, hashlib.sha256).digest()

        provider.token = lambda header, claims, sign=sign: forge(
            {**header, "alg": "HS256"}, claims, sign
        )
        assert refused(client, provider) == "algorithm"


def test_what_the_provider_announces_does_not_widen_the_list(
    client: ProviderClient, provider: FakeProvider
) -> None:
    provider.discovery["id_token_signing_alg_values_supported"] = ["RS512"]
    provider.algorithm = "RS512"

    assert refused(client, provider) == "algorithm"


@pytest.mark.parametrize(
    ("algorithm", "kind", "sent_along"),
    [("RS256", "RSA", False), ("ES256", "EC", False), ("ES256", "EC", True)],
)
def test_a_foreign_key_under_a_known_id_is_refused(
    client: ProviderClient,
    provider: FakeProvider,
    algorithm: str,
    kind: str,
    sent_along: bool,
) -> None:
    provider.listed = [public(signing_key("first", kind))]
    provider.key = signing_key("foreign", kind)
    provider.algorithm = algorithm
    provider.header = {"kid": "first"}
    if sent_along:
        provider.header["jwk"] = public(provider.key)

    assert refused(client, provider) == "signature"
    assert provider.calls["/jwks"] == 1


def test_an_oversized_header_is_refused(
    client: ProviderClient, provider: FakeProvider
) -> None:
    """The library reads 512 bytes at most, and an RSA key takes more."""
    provider.header = {"jwk": public(provider.key)}

    assert refused(client, provider) == "token_unreadable"


def test_a_key_id_that_is_no_text_is_refused(
    client: ProviderClient, provider: FakeProvider, clock: Clock
) -> None:
    log_in(client, provider)
    clock.now += NEW_KEYS_SECONDS
    provider.token = lambda header, claims: forge(
        {**header, "kid": 7}, claims, lambda _: b"zq"
    )

    assert refused(client, provider) == "token_unreadable"
    assert provider.calls["/jwks"] == 1  # not taken for a new key


def test_a_changed_token_is_refused(
    client: ProviderClient, provider: FakeProvider
) -> None:
    def change(header: dict[str, Any], claims: dict[str, Any]) -> str:
        head, _, signature = provider.sign(header, claims).split(".")
        body = forge({}, {**claims, "sub": "somebody else"}, lambda _: b"").split(".")
        return f"{head}.{body[1]}.{signature}"

    provider.token = change

    assert refused(client, provider) == "signature"


@pytest.mark.parametrize("token", ["", "zqtoken", "a.b.c", "a.b.c.d.e", "\u00e9.b.c"])
def test_no_token_at_all_is_refused(
    client: ProviderClient, provider: FakeProvider, token: str
) -> None:
    provider.token_answer = {"id_token": token}

    assert refused(client, provider) == "token_unreadable"


@pytest.mark.parametrize("token", [None, 7, ["zqtoken"]])
def test_an_answer_without_an_id_token_is_refused(
    client: ProviderClient, provider: FakeProvider, token: object
) -> None:
    provider.token_answer = {"id_token": token}

    assert refused(client, provider) == "token_missing"


def verify(token: str, keys: list[dict[str, Any]], nonce: str = NONCE) -> Any:
    return verify_id_token(
        token,
        keys,
        issuer=ISSUER,
        client_id=CLIENT_ID,
        nonce=nonce,
        access_token="zqaccess",
    )


def make_token(header: dict[str, Any], nonce: str = NONCE) -> str:
    now = int(time.time())
    claims = {"iss": ISSUER, "sub": SUBJECT, "aud": CLIENT_ID, "nonce": nonce}
    return FakeProvider().sign(
        {"alg": "RS256", **header}, {**claims, "iat": now, "exp": now + 300}
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"use": "enc"},
        {"key_ops": ["encrypt"]},
        {"alg": "PS256"},
        {"kty": "oct"},
        {"kid": "second"},
    ],
)
def test_a_key_for_something_else_is_not_used(changes: dict[str, Any]) -> None:
    with pytest.raises(UnknownKey):
        verify(make_token({"kid": "first"}), [public(signing_key("first"), **changes)])


def test_a_token_without_a_key_id_needs_a_single_key() -> None:
    first, second = public(signing_key("first")), public(signing_key("second"))
    token = make_token({})

    assert verify(token, [first])["sub"] == SUBJECT
    with pytest.raises(UnknownKey):
        verify(token, [first, second])


def test_a_weak_or_oversized_key_is_refused() -> None:
    weak = RSAKey.generate_key(1024, {"kid": "first"})
    good = signing_key("first")
    for entry in (public(weak), public(good, n="A" * 4000), public(good, n=7)):
        with pytest.raises(LoginFailed) as caught:
            verify(make_token({"kid": "first"}), [entry])
        assert caught.value.reason == "key_unusable"


def test_an_empty_nonce_never_matches() -> None:
    with pytest.raises(LoginFailed) as caught:
        verify(
            make_token({"kid": "first"}, nonce=""), [public(signing_key("first"))], ""
        )
    assert caught.value.reason == "claim_nonce"


# ------------------------------------------------------------------ keys that change


def test_a_new_signing_key_is_fetched_once(
    client: ProviderClient, provider: FakeProvider, clock: Clock
) -> None:
    log_in(client, provider)
    provider.rotate("second", keep=True)
    clock.now += NEW_KEYS_SECONDS

    for _ in range(3):
        assert log_in(client, provider).subject == SUBJECT

    assert provider.calls["/jwks"] == 2


def test_unknown_keys_do_not_cause_a_fetch_each(
    client: ProviderClient, provider: FakeProvider, clock: Clock
) -> None:
    log_in(client, provider)
    provider.header = {"kid": "nobody"}
    clock.now += NEW_KEYS_SECONDS

    for _ in range(5):
        assert refused(client, provider) == "unknown_key"
    assert provider.calls["/jwks"] == 2

    clock.now += NEW_KEYS_SECONDS
    assert refused(client, provider) == "unknown_key"
    assert provider.calls["/jwks"] == 3


def test_a_provider_that_names_no_keys_can_change_its_key(
    client: ProviderClient, provider: FakeProvider, clock: Clock
) -> None:
    provider.header = {"kid": None}
    provider.listed = [public(provider.key, kid=None)]
    log_in(client, provider)
    provider.key = signing_key("second")
    provider.listed = [public(provider.key, kid=None)]
    clock.now += NEW_KEYS_SECONDS

    assert log_in(client, provider).subject == SUBJECT


def test_a_withdrawn_key_stops_working_within_an_hour(
    client: ProviderClient, provider: FakeProvider, clock: Clock
) -> None:
    log_in(client, provider)
    provider.listed = [public(signing_key("second"))]
    clock.now += KEEP_SECONDS

    assert refused(client, provider) == "unknown_key"


def test_a_failed_fetch_of_new_keys_keeps_the_old_ones(
    client: ProviderClient, provider: FakeProvider, clock: Clock
) -> None:
    log_in(client, provider)
    provider.answers["/jwks"] = lambda request: send_json(request, {}, 500)
    provider.header = {"kid": "nobody"}
    clock.now += NEW_KEYS_SECONDS
    with pytest.raises(ProviderUnavailable):
        log_in(client, provider)

    provider.header = {}
    assert log_in(client, provider).subject == SUBJECT
    assert provider.calls["/jwks"] == 2


def test_a_failed_fetch_of_keys_is_remembered_for_a_moment(
    client: ProviderClient, provider: FakeProvider, clock: Clock
) -> None:
    provider.answers["/jwks"] = lambda request: send_json(request, {}, 500)
    for _ in range(3):
        with pytest.raises(ProviderUnavailable):
            log_in(client, provider)
    assert provider.calls["/jwks"] == 1

    del provider.answers["/jwks"]
    clock.now += KEEP_FAILURE_SECONDS
    assert log_in(client, provider).subject == SUBJECT


def test_keys_of_a_former_address_are_not_used(
    client: ProviderClient, provider: FakeProvider, clock: Clock
) -> None:
    client.start()
    clock.now += KEEP_FAILURE_SECONDS
    log_in(client, provider)  # so the keys are kept longer than the document
    provider.discovery["jwks_uri"] = f"{provider.issuer}/new-keys"
    listed = {"keys": [public(signing_key("second"))]}
    provider.answers["/new-keys"] = lambda request: send_json(request, listed)
    clock.now += KEEP_SECONDS - KEEP_FAILURE_SECONDS

    assert refused(client, provider) == "unknown_key"
    assert provider.calls["/new-keys"] == 1


@pytest.mark.parametrize("keys", [None, 7, "zqkeys", {"kid": "first"}])
def test_an_answer_without_a_list_of_keys_replaces_none(
    client: ProviderClient, provider: FakeProvider, clock: Clock, keys: object
) -> None:
    log_in(client, provider)
    provider.answers["/jwks"] = lambda request: send_json(request, {"keys": keys})
    provider.header = {"kid": "nobody"}
    clock.now += NEW_KEYS_SECONDS
    with pytest.raises(ProviderUnavailable) as caught:
        log_in(client, provider)
    assert caught.value.reason == "keys_failed"

    provider.header = {}
    assert log_in(client, provider).subject == SUBJECT


def test_an_entry_that_is_no_key_does_not_spoil_the_others(
    client: ProviderClient, provider: FakeProvider
) -> None:
    listed = {"keys": [None, "zqkey", ["zqkey"], public(provider.key)]}
    provider.answers["/jwks"] = lambda request: send_json(request, listed)

    assert log_in(client, provider).subject == SUBJECT


def test_a_hanging_fetch_of_new_keys_holds_up_only_who_needs_them(
    client: ProviderClient, provider: FakeProvider, clock: Clock
) -> None:
    client.start()
    clock.now += KEEP_FAILURE_SECONDS
    log_in(client, provider)  # so the keys are kept longer than the document
    known = provider.key
    provider.rotate("second", keep=True)
    clock.now += KEEP_SECONDS - KEEP_FAILURE_SECONDS - 1
    asked, go_on = threading.Event(), threading.Event()

    def hang(request: BaseHTTPRequestHandler) -> None:
        asked.set()
        go_on.wait(20)
        send_json(request, {"keys": provider.listed})

    provider.answers["/jwks"] = hang
    results: list[str] = []

    def login() -> None:
        try:
            results.append(log_in(client, provider).subject)
        except LoginError as error:
            results.append(error.reason)

    threads = [threading.Thread(target=login) for _ in range(2)]
    try:
        threads[0].start()
        assert asked.wait(4)
        provider.key = known
        clock.now += 1  # the document is fetched again meanwhile
        assert log_in(client, provider).subject == SUBJECT
        assert results == [], "it waited for the fetch"

        provider.key = signing_key("second")
        threads[1].start()
        threads[1].join(0.3)
        assert results == [], "refused, though its key is on the way"
    finally:
        go_on.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join(10)
    assert results == [SUBJECT] * 2
    assert provider.calls["/jwks"] == 2  # one for both
    assert provider.calls[DISCOVERY] == 2


# --------------------------------------------------------------- discovery and answers


def test_nothing_is_fetched_before_the_first_login(
    client: ProviderClient, provider: FakeProvider, clock: Clock
) -> None:
    assert not provider.calls
    client.start()
    client.start()
    assert provider.calls == {DISCOVERY: 1}

    clock.now += KEEP_SECONDS
    client.start()
    assert provider.calls == {DISCOVERY: 2}


def test_one_fetch_of_the_document_serves_all_who_wait(
    client: ProviderClient, provider: FakeProvider
) -> None:
    go_on = threading.Event()

    def hang(request: BaseHTTPRequestHandler) -> None:
        go_on.wait(20)
        send_json(request, provider.document())

    provider.answers[DISCOVERY] = hang
    results: list[str] = []

    def start() -> None:
        try:
            client.start()
            results.append("started")
        except LoginError as error:
            results.append(error.reason)

    threads = [threading.Thread(target=start) for _ in range(MAX_CALLS + 1)]
    for thread in threads:
        thread.start()
    try:
        ends = time.monotonic() + 4
        while not results:  # one is turned away once the others have every place
            assert time.monotonic() < ends, "nobody was turned away"
            time.sleep(0.01)
        time.sleep(0.2)  # for a second fetch, if there were one
        assert results == ["busy"]
    finally:
        go_on.set()
        for thread in threads:
            thread.join(10)
    assert results == ["busy"] + ["started"] * MAX_CALLS
    assert provider.calls[DISCOVERY] == 1


def test_a_failure_is_remembered_for_a_moment(
    client: ProviderClient, provider: FakeProvider, clock: Clock
) -> None:
    provider.answers[DISCOVERY] = lambda request: send_json(request, {}, 503)
    for _ in range(3):
        with pytest.raises(ProviderUnavailable):
            client.start()
    assert provider.calls[DISCOVERY] == 1

    del provider.answers[DISCOVERY]
    clock.now += KEEP_FAILURE_SECONDS
    client.start()


def test_a_dead_provider_stops_only_new_logins() -> None:
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        # Building the client, which a start of the API will do, needs no provider.
        client = ProviderClient(settings_for(f"http://127.0.0.1:{port}"))
        with pytest.raises(ProviderUnavailable) as caught:
            client.start()
    assert caught.value.reason == "discovery_failed"


def document(**changes: Any) -> dict[str, Any]:
    found = {
        "issuer": ISSUER,
        "authorization_endpoint": f"{ISSUER}/authorize",
        "token_endpoint": f"{ISSUER}/token",
        "jwks_uri": "https://keys.example.net/jwks",
        **changes,
    }
    return {name: value for name, value in found.items() if value is not None}


def test_a_good_document_is_accepted() -> None:
    assert read_metadata(document(), ISSUER).auth_method == "client_secret_basic"


@pytest.mark.parametrize(
    "issuer",
    [f"{ISSUER}/", ISSUER.upper(), "https://other.example.com", None, [ISSUER]],
)
def test_a_document_of_another_issuer_is_refused(issuer: object) -> None:
    with pytest.raises(ProviderUnavailable) as caught:
        read_metadata(document(issuer=issuer), ISSUER)
    assert caught.value.reason == "discovery_issuer"


@pytest.mark.parametrize(
    "name", ["authorization_endpoint", "token_endpoint", "jwks_uri"]
)
@pytest.mark.parametrize(
    "url",
    [
        None,
        7,
        "/relative",
        "http://login.example.com/x",
        # This machine, too: the provider itself is not on it.
        "http://127.0.0.1/x",
        "file:///etc/passwd",
        "https://person:zq@login.example.com/x",
        "https://login.example.com/x#y",
    ],
)
def test_an_unsafe_address_in_the_document_is_refused(name: str, url: object) -> None:
    with pytest.raises(ProviderUnavailable) as caught:
        read_metadata(document(**{name: url}), ISSUER)
    assert caught.value.reason == "discovery_address"


def test_a_provider_that_wants_another_client_login_is_refused() -> None:
    for methods in (["private_key_jwt"], [], "client_secret_basic"):
        with pytest.raises(ProviderUnavailable) as caught:
            read_metadata(
                document(token_endpoint_auth_methods_supported=methods), ISSUER
            )
        assert caught.value.reason == "discovery_client_login"


def test_no_proxy_sees_a_login_on_this_machine(
    client: ProviderClient, provider: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is unencrypted, so a proxy could read the client secret."""
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    with fake_provider() as proxy:
        monkeypatch.setenv("http_proxy", proxy.issuer)

        assert log_in(client, provider).subject == SUBJECT

        assert not proxy.calls


def test_an_https_provider_is_asked_over_https() -> None:
    asked: list[str] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        asked.append(str(request.url))
        return httpx2.Response(200, json=document(issuer=f"{ISSUER}/"))

    client = ProviderClient(
        settings_for(f"{ISSUER}/"), transport=httpx2.MockTransport(answer)
    )

    assert client.start().url.startswith(f"{ISSUER}/authorize?")
    assert asked == [f"{ISSUER}{DISCOVERY}"]


def redirect(request: BaseHTTPRequestHandler) -> None:
    send_json(request, {}, 302, Location="/elsewhere")


def huge(request: BaseHTTPRequestHandler) -> None:
    send_json(request, {"padding": "x" * MAX_ANSWER_BYTES})


def compressed(request: BaseHTTPRequestHandler) -> None:
    send_json(request, {}, Content_Encoding="gzip")


def nested(request: BaseHTTPRequestHandler) -> None:
    body = b"[" * 100_000
    request.send_response(200)
    request.send_header("Content-Length", str(len(body)))
    request.end_headers()
    request.wfile.write(body)


def not_an_object(request: BaseHTTPRequestHandler) -> None:
    send_json(request, ["zq"])


@pytest.mark.parametrize("path", [DISCOVERY, "/token", "/jwks"])
@pytest.mark.parametrize(
    ("answer", "detail"),
    [
        (redirect, "redirect"),
        (huge, "too_large"),
        (compressed, "compressed"),
        (nested, "Error"),
        (not_an_object, "Error"),
    ],
)
def test_an_unusable_answer_is_refused(
    client: ProviderClient,
    provider: FakeProvider,
    caplog: pytest.LogCaptureFixture,
    path: str,
    answer: Callable[[BaseHTTPRequestHandler], None],
    detail: str,
) -> None:
    provider.answers[path] = answer

    with pytest.raises(ProviderUnavailable):
        log_in(client, provider)

    assert provider.calls["/elsewhere"] == 0
    [line] = [
        r.getMessage() for r in caplog.records if "did not work" in r.getMessage()
    ]
    assert detail in line


@pytest.mark.parametrize("path", [DISCOVERY, "/jwks"])
@pytest.mark.parametrize("status", [203, 404, 500])
def test_only_an_answer_with_status_200_is_read(
    client: ProviderClient, provider: FakeProvider, path: str, status: int
) -> None:
    good = {DISCOVERY: provider.document(), "/jwks": {"keys": provider.listed}}[path]
    provider.answers[path] = lambda request: send_json(request, good, status)

    with pytest.raises(ProviderUnavailable):
        log_in(client, provider)


@pytest.mark.parametrize("part", ["headers", "body"])
def test_an_answer_that_drips_ends_in_time(
    client: ProviderClient,
    provider: FakeProvider,
    monkeypatch: pytest.MonkeyPatch,
    part: str,
) -> None:
    """Each byte comes well within the limit; only the whole answer does not."""
    monkeypatch.setattr(provider_module, "CALL_SECONDS", 0.6)
    done = threading.Event()

    def drip(request: BaseHTTPRequestHandler) -> None:
        request.wfile.write(b"HTTP/1.1 200 OK\r\n")
        if part == "body":
            request.wfile.write(b"Content-Length: 1000\r\n\r\n")
        else:
            request.wfile.write(b"X-Slow: ")
        try:
            for _ in range(50):  # an end, should the limit not work
                if done.wait(0.1):
                    break
                request.wfile.write(b"x")
                request.wfile.flush()
        except OSError:
            pass

    provider.answers[DISCOVERY] = drip
    began = time.monotonic()
    try:
        with pytest.raises(ProviderUnavailable):
            client.start()
        assert time.monotonic() - began < 3
    finally:
        done.set()


def test_a_hanging_provider_does_not_use_up_the_threads(
    client: ProviderClient, provider: FakeProvider
) -> None:
    client.start()  # the document is known, so each login gets to the token endpoint
    go_on = threading.Event()

    def hang(request: BaseHTTPRequestHandler) -> None:
        go_on.wait(20)
        send_json(request, {"error": "invalid_grant"}, 400)

    provider.answers["/token"] = hang
    results: list[str] = []

    def login() -> None:
        try:
            log_in(client, provider)
        except LoginError as error:
            results.append(error.reason)

    threads = [threading.Thread(target=login) for _ in range(MAX_CALLS)]
    for thread in threads:
        thread.start()
    try:
        ends = time.monotonic() + 4
        while provider.calls["/token"] < MAX_CALLS:
            assert time.monotonic() < ends, "the calls do not hang"
            time.sleep(0.01)
        with pytest.raises(LoginBusy):
            log_in(client, provider)
        client.start()  # needs no call, so it is not held up
    finally:
        go_on.set()
        for thread in threads:
            thread.join(10)
    assert results == ["code_refused"] * MAX_CALLS

    del provider.answers["/token"]
    assert log_in(client, provider).subject == SUBJECT  # the places are free again


# -------------------------------------------------------------------------- the code


def test_another_verifier_is_refused(
    client: ProviderClient, provider: FakeProvider
) -> None:
    begun = client.start()
    code = provider.authorize(begun.url)

    with pytest.raises(LoginFailed) as caught:
        client.complete(code=code, nonce=begun.nonce, code_verifier="v" * 43)
    assert caught.value.reason == "code_refused"


def test_a_code_works_once(client: ProviderClient, provider: FakeProvider) -> None:
    begun = client.start()
    code = provider.authorize(begun.url)
    values = {"code": code, "nonce": begun.nonce, "code_verifier": begun.code_verifier}
    client.complete(**values)

    with pytest.raises(LoginFailed) as caught:
        client.complete(**values)
    assert caught.value.reason == "code_refused"


@pytest.mark.parametrize(
    "changes",
    [
        {"code": ""},
        {"code": "x" * 5000},
        {"code": "a\r\nb"},
        {"code": "caf\u00e9"},
        {"nonce": ""},
        {"code_verifier": ""},
        {"code_verifier": "short"},
    ],
)
def test_a_malformed_callback_reaches_no_provider(
    client: ProviderClient, provider: FakeProvider, changes: dict[str, str]
) -> None:
    values = {"code": "zqcode", "nonce": NONCE, "code_verifier": "v" * 43, **changes}

    with pytest.raises(LoginFailed) as caught:
        client.complete(**values)
    assert caught.value.reason == "request_invalid"
    assert not provider.calls


@pytest.mark.parametrize(
    ("announced", "named", "works"),
    [
        (False, None, True),
        (False, "own", True),
        (True, "own", True),
        (True, None, False),
        (False, "https://other.example.com", False),
        (False, "", False),
    ],
)
def test_the_callback_must_come_from_the_provider(
    client: ProviderClient,
    provider: FakeProvider,
    announced: bool,
    named: str | None,
    works: bool,
) -> None:
    provider.discovery["authorization_response_iss_parameter_supported"] = announced
    begun = client.start()
    code = provider.authorize(begun.url)

    def complete() -> str:
        return client.complete(
            code=code,
            nonce=begun.nonce,
            code_verifier=begun.code_verifier,
            issuer=provider.issuer if named == "own" else named,
        ).subject

    if works:
        assert complete() == SUBJECT
    else:
        with pytest.raises(LoginFailed) as caught:
            complete()
        assert caught.value.reason == "callback_issuer"
        assert provider.calls["/token"] == 0  # the code was not sent


def test_a_refused_client_is_not_the_persons_fault(
    provider: FakeProvider, caplog: pytest.LogCaptureFixture
) -> None:
    client = ProviderClient(settings_for(provider.issuer, client_secret="zqwrong"))

    with pytest.raises(ProviderUnavailable):
        log_in(client, provider)
    assert "invalid_client" in caplog.text


# ------------------------------------------------------------------ groups and names


@pytest.mark.parametrize(
    ("claims", "groups", "left_out"),
    [
        ({}, (), False),
        ({"groups": "one"}, ("one",), False),
        ({"groups": ["one", 7, None, "", "a\u0000b", "\ud800"]}, ("one",), False),
        ({"groups": {"one": True}}, (), False),
        ({"_claim_names": {"groups": "src1"}}, (), True),
        ({"hasgroups": True}, (), True),
        ({"groups": ["one"], "hasgroups": True}, ("one",), False),
    ],
)
def test_groups_are_read_as_they_come(
    client: ProviderClient,
    provider: FakeProvider,
    claims: dict[str, Any],
    groups: tuple[str, ...],
    left_out: bool,
) -> None:
    provider.claims = claims

    person = log_in(client, provider)

    assert (person.groups, person.groups_left_out) == (groups, left_out)


@pytest.mark.parametrize(
    ("value", "shown"),
    [("x" * 320, True), ("x" * 321, False), ("", False), ("a\nb", False), (7, False)],
)
def test_only_a_name_fit_to_show_is_kept(
    client: ProviderClient, provider: FakeProvider, value: object, shown: bool
) -> None:
    provider.claims = {"name": value, "email": value}

    person = log_in(client, provider)

    expected = value if shown else None
    assert (person.name, person.email) == (expected, expected)


def test_the_name_of_the_groups_claim_is_a_setting(provider: FakeProvider) -> None:
    provider.claims = {"roles": ["operator"], "groups": ["other"], "email": 7}
    client = ProviderClient(settings_for(provider.issuer, groups_claim="roles"))

    person = log_in(client, provider)

    assert person.groups == ("operator",)
    assert person.email is None


# -------------------------------------------------------------------------- secrets


def everything_about(error: BaseException) -> str:
    """The error and whatever hangs on it, as any log handler could write it."""
    assert error.__cause__ is None
    assert error.__context__ is None or error.__suppress_context__
    return "".join(traceback.format_exception(error)) + repr(error)


def test_no_log_line_holds_code_token_or_email(
    client: ProviderClient, provider: FakeProvider, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    begun = client.start()
    code = provider.authorize(begun.url)
    values = {"code": code, "nonce": begun.nonce, "code_verifier": begun.code_verifier}
    person = client.complete(**values)
    shown = [caplog.text, repr(begun), repr(person), repr(client), str(person)]

    def fail(change: Callable[[], None]) -> None:
        change()
        with pytest.raises(LoginError) as caught:
            log_in(client, provider)
        shown.append(everything_about(caught.value))

    with pytest.raises(LoginFailed) as caught:  # the provider's own text
        client.complete(**values)
    shown.append(everything_about(caught.value))
    fail(lambda: provider.claims.update(aud="zqother"))
    fail(lambda: provider.header.update(kid="zqunknown"))
    fail(lambda: provider.token_answer.update(id_token="zqgarbage"))
    fail(
        lambda: provider.answers.update(
            {"/token": lambda r: send_json(r, {"error": "zqerror"}, 400)}
        )
    )
    fail(
        lambda: provider.answers.update(
            {"/token": lambda r: send_json(r, {"error": "zqerror"})}
        )
    )
    shown.append(caplog.text)

    text = "\n".join(shown)
    assert "claim_aud" in text and "status_400" in text  # it did look at the lines
    assert "zq" not in text
    for secret in (begun.state, begun.nonce, begun.code_verifier):
        assert secret not in text
    assert provider.last_id_token.split(".")[1] not in text
