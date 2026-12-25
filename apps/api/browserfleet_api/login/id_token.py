"""Check an ID token as OpenID Connect Core 3.1.3.7 says. No network, no state.

The signature and most claims are checked by joserfc and Authlib. What they let
through is checked here: a second audience, an empty subject, an empty ``azp`` and an
empty ``at_hash``. The key is chosen here too, so a token can only be checked with a
public key of the kind its algorithm needs.
"""

import json
from typing import Any, cast

from authlib.oidc import core  # pyright: ignore[reportMissingTypeStubs]
from joserfc import jws, jwt
from joserfc.errors import BadSignatureError, ClaimError, UnsupportedAlgorithmError
from joserfc.jwk import ECKey, RSAKey

from browserfleet_api.login.errors import LoginFailed

# Fixed here, whatever the provider announces: no "none", and no HMAC, which would
# take a public key or the client secret for a signing key.
ALGORITHMS = {"RS256": "RSA", "PS256": "RSA", "ES256": "EC"}
CLOCK_TOLERANCE_SECONDS = 60
MAX_SUBJECT = 255
_PUBLIC_PARTS = {"RSA": ("n", "e"), "EC": ("crv", "x", "y")}
_MAX_KEY_PART = 2048  # characters; an RSA key of 8192 bits has 1366
_MIN_RSA_BITS = 2048
_CLAIMS = frozenset(
    {"iss", "sub", "aud", "exp", "iat", "nbf", "azp", "nonce", "at_hash"}
)
_core: Any = core  # Authlib ships no types


class UnknownKey(Exception):
    """None of the keys fits. The provider may have new ones."""


def _header(token: str) -> tuple[str, str | None]:
    """The algorithm and the key ID, which are only believed to pick a key."""
    header: dict[str, Any] = jws.extract_compact(token.encode()).headers()
    algorithm, key_id = header.get("alg"), header.get("kid")
    if algorithm not in ALGORITHMS:
        raise LoginFailed("algorithm")
    if key_id is not None and not isinstance(key_id, str):
        raise LoginFailed("token_unreadable")
    return cast(str, algorithm), key_id


def _fits(key: dict[str, Any], algorithm: str, key_id: str | None) -> bool:
    operations = key.get("key_ops")
    return (
        (key_id is None or key.get("kid") == key_id)
        and key.get("kty") == ALGORITHMS[algorithm]
        and key.get("use") in (None, "sig")
        and key.get("alg") in (None, algorithm)
        and (operations is None or "verify" in operations)
    )


def _import(key: dict[str, Any]) -> RSAKey | ECKey:
    """Only the public parts: importing a private key can be made to cost minutes."""
    kind = cast(str, key["kty"])
    public: dict[str, str | list[str]] = {"kty": kind}
    for name in _PUBLIC_PARTS[kind]:
        part = key.get(name)
        if not isinstance(part, str) or len(part) > _MAX_KEY_PART:
            raise LoginFailed("key_unusable")
        public[name] = part
    if kind == "EC":
        return ECKey.import_key(public)
    imported = RSAKey.import_key(public)
    if imported.public_key.key_size < _MIN_RSA_BITS:
        raise LoginFailed("key_unusable")
    return imported


def _signed_claims(token: str, keys: list[dict[str, Any]]) -> jwt.Token:
    algorithm, key_id = _header(token)
    fitting = [key for key in keys if _fits(key, algorithm, key_id)]
    if len(fitting) != 1:  # without a key ID there must be no choice
        raise UnknownKey
    key = _import(fitting[0])
    registry = jws.JWSRegistry(algorithms=[algorithm], strict_check_header=False)
    try:
        return jwt.decode(token, key, registry=registry)
    except BadSignatureError:
        if key_id is not None:
            raise
    raise UnknownKey  # a provider that names no keys may have changed its only one


def _check_claims(
    signed: jwt.Token,
    *,
    issuer: str,
    client_id: str,
    nonce: str,
    access_token: str | None,
) -> None:
    claims = signed.claims
    options = {
        "iss": {"essential": True, "value": issuer},
        "aud": {"essential": True, "value": client_id},
        "sub": {"essential": True},
    }
    known = {"nonce": nonce, "client_id": client_id, "access_token": access_token}
    _core.CodeIDToken(claims, signed.header, options, known).validate(
        leeway=CLOCK_TOLERANCE_SECONDS
    )
    # From here on: what the library accepts and we do not.
    if claims["aud"] not in (client_id, [client_id]):
        raise LoginFailed("claim_aud")
    if "azp" in claims and claims["azp"] != client_id:
        raise LoginFailed("claim_azp")
    subject = claims["sub"]
    if (
        len(subject) > MAX_SUBJECT
        or not subject.strip()
        or not subject.isascii()
        or not subject.isprintable()
    ):
        raise LoginFailed("claim_sub")
    if "at_hash" in claims and not (claims["at_hash"] and access_token):
        raise LoginFailed("claim_at_hash")


def _refusal(error: Exception) -> str:
    if isinstance(error, LoginFailed):
        return error.reason
    if isinstance(error, ClaimError):
        return f"claim_{error.claim}" if error.claim in _CLAIMS else "claim_other"
    if isinstance(error, BadSignatureError):
        return "signature"
    if isinstance(error, UnsupportedAlgorithmError):
        return "algorithm"
    return "token_unreadable"


def verify_id_token(
    token: str,
    keys: list[dict[str, Any]],
    *,
    issuer: str,
    client_id: str,
    nonce: str,
    access_token: str | None,
) -> dict[str, Any]:
    """The claims of a token that passed every check.

    Raises ``LoginFailed``, or ``UnknownKey`` if newer keys may help. Whatever else
    goes wrong inside is a refusal too, and its text, which may quote the token, is
    left behind.
    """
    if not nonce:  # the library would skip the check
        raise LoginFailed("claim_nonce")
    try:
        signed = _signed_claims(token, keys)
        _check_claims(
            signed,
            issuer=issuer,
            client_id=client_id,
            nonce=nonce,
            access_token=access_token,
        )
        return signed.claims
    except UnknownKey:
        raise
    except Exception as error:  # noqa: BLE001  (fail closed)
        reason = _refusal(error)
    raise LoginFailed(reason)


def read_object(content: bytes) -> dict[str, Any]:
    """A JSON object, or ``ValueError``, also for one nested too deeply to read."""
    try:
        value: Any = json.loads(content)
    except RecursionError:
        value = None
    if isinstance(value, dict):
        return cast(dict[str, Any], value)
    raise ValueError("not a JSON object")
