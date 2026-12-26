"""
MusicGrabber - OpenID Connect (OIDC) single sign-on

Optional sign-in through an external identity provider (Pocket ID, Keycloak,
Authentik, any standards-compliant OP) alongside the local password login. It is
off unless OIDC_ENABLED is true and an issuer plus client id are configured, so
an image carrying this module behaves exactly like upstream until someone asks
for it.

Flow, all of it standard authorization-code with PKCE:

    GET  /api/auth/oidc/login     -> 302 to the provider's authorization endpoint
    GET  /api/auth/oidc/callback  -> verify, exchange the code, link the identity
                                     to a local account, park the MusicGrabber
                                     session token in a short-lived cookie
    POST /api/auth/oidc/session   -> the UI trades that cookie for the token

The browser never receives the local session token in a URL. The callback writes
it to an HttpOnly cookie scoped to the OIDC routes, and the UI collects it once;
that keeps request authentication exactly as it was (a Bearer header), rather
than introducing a session cookie that every state-changing endpoint would then
have to guard against CSRF.

Identity comes from a verified id_token when the provider returns one, and from
/userinfo otherwise. Verification covers signature, issuer, audience and expiry;
the JWKS is cached, and a signing-key rotation simply refetches it once.
"""

import base64
import hashlib
import hmac
import os
import secrets
import sqlite3
import threading
import time
from urllib.parse import urlencode

import httpx

try:  # Imported lazily so a deployment with OIDC off never needs the extra wheel.
    import jwt as pyjwt
    from jwt import PyJWKSet
except Exception:  # pragma: no cover - only reached on a stripped-down image
    pyjwt = None
    PyJWKSet = None

from core.auth import create_user, get_user_by_id, get_user_by_username
from core.db import db_conn

# An in-flight authorization lives at most this long. A sign-in that takes longer
# than ten minutes has been abandoned, and holding state for it is pointless.
PENDING_TTL_SECONDS = 600
# Ceiling on concurrent in-flight authorizations, so an open /login endpoint cannot
# grow the dict without bound. Anyone past it starts over, which costs one redirect.
PENDING_MAX = 500
DISCOVERY_TTL_SECONDS = 3600
JWKS_TTL_SECONDS = 3600


class OIDCError(Exception):
    """A sign-in that cannot proceed. The message is shown to the user."""


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


OIDC_ENABLED = _env_bool("OIDC_ENABLED", False)
# A trailing slash here is not cosmetic: providers compare the issuer string
# verbatim, and `https://idp/` never equals `https://idp`.
OIDC_ISSUER = (os.getenv("OIDC_ISSUER") or "").strip().rstrip("/")
OIDC_CLIENT_ID = (os.getenv("OIDC_CLIENT_ID") or "").strip()
# Optional: a public client using PKCE sends no secret, and one is never required
# to make the flow work.
OIDC_CLIENT_SECRET = (os.getenv("OIDC_CLIENT_SECRET") or "").strip()
OIDC_SCOPES = (os.getenv("OIDC_SCOPES") or "openid profile email").strip()
OIDC_BUTTON_LABEL = (os.getenv("OIDC_BUTTON_LABEL") or "Sign in with SSO").strip()
# Pin every identity that gets through to one local account. The common case for
# a one-person install, and it keeps working when the provider's username claim
# has nothing to do with the local username.
OIDC_LINK_USERNAME = (os.getenv("OIDC_LINK_USERNAME") or "").strip()
OIDC_USERNAME_CLAIM = (os.getenv("OIDC_USERNAME_CLAIM") or "preferred_username").strip()
# Matching the provider's username claim against local accounts is off by default:
# the claim is whatever the provider says it is, and a self-service provider that
# lets someone choose "admin" would otherwise hand them that local account.
OIDC_MATCH_BY_CLAIM = _env_bool("OIDC_MATCH_BY_CLAIM", False)
OIDC_AUTO_CREATE = _env_bool("OIDC_AUTO_CREATE", False)
OIDC_DEFAULT_ROLE = (os.getenv("OIDC_DEFAULT_ROLE") or "user").strip().lower()
# Optional comma-separated allow list, matched on the verified email claim.
OIDC_ALLOWED_EMAILS = {
    entry.strip().lower()
    for entry in (os.getenv("OIDC_ALLOWED_EMAILS") or "").split(",")
    if entry.strip()
}
# Only needed when the provider's registered redirect differs from what the app
# can infer from the request (a proxy that rewrites Host, for instance).
OIDC_REDIRECT_URI = (os.getenv("OIDC_REDIRECT_URI") or "").strip()

# The signature algorithms accepted for an id_token. Every entry is asymmetric;
# "none" and the HMAC family are deliberately absent, so a token cannot be
# signed with material the client itself published.
ID_TOKEN_ALGORITHMS = [
    "RS256", "RS384", "RS512",
    "PS256", "PS384", "PS512",
    "ES256", "ES384", "ES512",
    "EdDSA",
]


# =============================================================================
# Configuration
# =============================================================================

def is_enabled() -> bool:
    """True when enough configuration exists to offer the button at all."""
    return bool(OIDC_ENABLED and OIDC_ISSUER and OIDC_CLIENT_ID)


def button_label() -> str:
    return OIDC_BUTTON_LABEL


def redirect_uri(scheme: str, host: str, root_path: str = "") -> str:
    """The callback URL to register with the provider.

    Explicit OIDC_REDIRECT_URI wins; otherwise it is rebuilt from the request so
    that a self-hosted install works without extra configuration.
    """
    if OIDC_REDIRECT_URI:
        return OIDC_REDIRECT_URI
    prefix = (root_path or "").rstrip("/")
    return f"{scheme}://{host}{prefix}/api/auth/oidc/callback"


def _require_httpx_ready() -> None:
    if pyjwt is None:  # pragma: no cover
        raise OIDCError(
            "Single sign-on needs the PyJWT package; this image was built without it."
        )


# =============================================================================
# Provider metadata
# =============================================================================

_discovery_cache: dict = {}
_discovery_lock = threading.Lock()


def discovery() -> dict:
    """The provider's metadata document, fetched once and cached."""
    now = time.time()
    with _discovery_lock:
        cached = _discovery_cache.get("doc")
        if cached and now - _discovery_cache.get("at", 0) < DISCOVERY_TTL_SECONDS:
            return cached

    url = f"{OIDC_ISSUER}/.well-known/openid-configuration"
    try:
        with httpx.Client(timeout=15, follow_redirects=True) as client:
            response = client.get(url)
            response.raise_for_status()
            doc = response.json()
    except Exception as exc:
        raise OIDCError(f"Could not reach the identity provider: {exc}") from exc

    for key in ("authorization_endpoint", "token_endpoint", "issuer"):
        if not doc.get(key):
            raise OIDCError(
                f"The identity provider's discovery document is missing {key}."
            )

    # A discovery document fetched from OIDC_ISSUER that names some *other*
    # issuer is either a misconfiguration or an attempt to point us at a
    # different provider's keys. Neither is worth proceeding with.
    if (doc.get("issuer") or "").rstrip("/") != OIDC_ISSUER:
        raise OIDCError(
            "The identity provider's discovery document names a different issuer."
        )

    with _discovery_lock:
        _discovery_cache["doc"] = doc
        _discovery_cache["at"] = time.time()
    return doc


_jwks_cache: dict = {}
_jwks_lock = threading.Lock()


def _load_jwks(jwks_uri: str) -> dict:
    """The provider's key set, from cache while it is fresh."""
    now = time.time()
    with _jwks_lock:
        entry = _jwks_cache.get(jwks_uri)
        if entry and now - entry["at"] <= JWKS_TTL_SECONDS:
            return entry

    try:
        with httpx.Client(timeout=15, follow_redirects=True) as client:
            response = client.get(jwks_uri)
            response.raise_for_status()
            keys = PyJWKSet.from_dict(response.json())
    except Exception as exc:
        raise OIDCError(f"Could not fetch the provider's signing keys: {exc}") from exc
    entry = {"keys": keys, "at": time.time()}
    with _jwks_lock:
        _jwks_cache[jwks_uri] = entry
    return entry


def _match_key(entry: dict, kid: str):
    for key in entry["keys"].keys:
        if kid and key.key_id and key.key_id != kid:
            continue
        return key.key
    return None


def _signing_key(kid: str, jwks_uri: str):
    entry = _load_jwks(jwks_uri)
    key = _match_key(entry, kid)
    if key is not None:
        return key

    # A key set that does not name our kid means the provider rotated it between
    # the discovery fetch and now. Drop the stale entry and fetch once more; only
    # a second miss is a real failure, not a cache that is one rotation behind.
    with _jwks_lock:
        _jwks_cache.pop(jwks_uri, None)
    key = _match_key(_load_jwks(jwks_uri), kid)
    if key is not None:
        return key
    raise OIDCError("The identity provider's signing key could not be matched.")


# =============================================================================
# PKCE and in-flight authorization state
# =============================================================================

def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def new_verifier() -> str:
    """A PKCE code verifier: 43-128 unreserved characters, generated from 48 bytes."""
    return _b64url(os.urandom(48))


def challenge_for(verifier: str) -> str:
    return _b64url(hashlib.sha256(verifier.encode("ascii")).digest())


_pending: dict[str, dict] = {}
_pending_lock = threading.Lock()


def _remember(state: str, entry: dict) -> None:
    now = time.time()
    with _pending_lock:
        if len(_pending) >= PENDING_MAX:
            for key in [k for k, v in _pending.items() if v["expires_at"] <= now]:
                _pending.pop(key, None)
            if len(_pending) >= PENDING_MAX:
                # Still full: drop the oldest rather than refuse to start a login.
                oldest = min(_pending, key=lambda k: _pending[k]["created_at"])
                _pending.pop(oldest, None)
        entry["created_at"] = now
        entry["expires_at"] = now + PENDING_TTL_SECONDS
        _pending[state] = entry


def _take(state: str) -> dict | None:
    """Consume the pending authorization for `state`. Single use, by design."""
    with _pending_lock:
        entry = _pending.pop(state, None)
    if entry is None or entry["expires_at"] <= time.time():
        return None
    return entry


def pending_link_target(state: str) -> str | None:
    """The signed-in account a pending authorization means to link, if any.

    A peek, not a take: finish_login still consumes the entry, so the single-use
    rule is unchanged. None means an ordinary sign-in.
    """
    with _pending_lock:
        entry = _pending.get(state)
    return (entry or {}).get("link_user_id")


def discard(state: str) -> None:
    """Forget a pending authorization the provider has already refused."""
    with _pending_lock:
        _pending.pop(state, None)


def pending_count() -> int:
    """Test/debug helper: how many authorizations are in flight."""
    return len(_pending)


# =============================================================================
# The two halves of the flow
# =============================================================================

def begin_login(redirect: str, link_user_id: str | None = None) -> tuple[str, str]:
    """Build the authorization URL and remember the state behind it.

    Returns the URL and the state value. The caller also stores that state in a
    browser cookie, so the callback can prove this browser started the sign-in
    rather than one someone else began and handed over.

    `link_user_id` turns the round trip into "link this identity to the account
    that is already signed in" rather than a sign-in. Only a route that has
    authenticated that account may pass it.
    """
    doc = discovery()
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    verifier = new_verifier()

    _remember(state, {
        "verifier": verifier, "nonce": nonce, "redirect_uri": redirect,
        "link_user_id": link_user_id,
    })

    params = {
        "response_type": "code",
        "client_id": OIDC_CLIENT_ID,
        "redirect_uri": redirect,
        "scope": OIDC_SCOPES,
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge_for(verifier),
        "code_challenge_method": "S256",
    }
    separator = "&" if "?" in doc["authorization_endpoint"] else "?"
    return f"{doc['authorization_endpoint']}{separator}{urlencode(params)}", state


def _verify_id_token(id_token: str, doc: dict) -> dict:
    """Signature, issuer, audience and expiry, then the claims."""
    _require_httpx_ready()
    header = pyjwt.get_unverified_header(id_token)
    alg = header.get("alg", "")
    if alg not in ID_TOKEN_ALGORITHMS:
        raise OIDCError(
            "The identity provider signed its token with an algorithm this server "
            f"does not accept ({alg or 'none'})."
        )
    key = _signing_key(header.get("kid", ""), doc.get("jwks_uri", ""))
    try:
        return pyjwt.decode(
            id_token,
            key,
            algorithms=[alg],
            audience=OIDC_CLIENT_ID,
            issuer=doc.get("issuer", OIDC_ISSUER),
            options={"require": ["exp", "iat", "sub"]},
            leeway=60,
        )
    except Exception as exc:
        raise OIDCError(f"The identity provider's token did not verify: {exc}") from exc


def finish_login(code: str, state: str) -> dict:
    """Exchange the code and return verified claims for the person signing in."""
    entry = _take(state)
    if entry is None:
        raise OIDCError("This sign-in has expired or was not started here. Try again.")

    doc = discovery()
    payload = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": entry["redirect_uri"],
        "client_id": OIDC_CLIENT_ID,
        "code_verifier": entry["verifier"],
    }
    if OIDC_CLIENT_SECRET:
        payload["client_secret"] = OIDC_CLIENT_SECRET

    try:
        with httpx.Client(timeout=20, follow_redirects=True) as client:
            response = client.post(doc["token_endpoint"], data=payload)
            if response.status_code >= 400:
                raise OIDCError(
                    "The identity provider rejected the sign-in "
                    f"({response.status_code}): {response.text[:200]}"
                )
            tokens = response.json()

            id_token = tokens.get("id_token", "")
            if id_token:
                claims = _verify_id_token(id_token, doc)
                expected_nonce = entry.get("nonce", "")
                received_nonce = claims.get("nonce") or ""
                # A token without a nonce is as untrustworthy as one with the
                # wrong nonce: it is the only proof the reply belongs to this
                # particular sign-in instead of a replay of someone else's.
                if not expected_nonce or not received_nonce or not hmac.compare_digest(
                    received_nonce.encode("utf-8"), expected_nonce.encode("utf-8")
                ):
                    raise OIDCError("The identity provider's reply did not match this sign-in.")
                return claims

            # No id_token: ask /userinfo. Still trustworthy, because the code was
            # redeemed over TLS with our own PKCE verifier and the access token is
            # the provider's answer to that specific exchange.
            access_token = tokens.get("access_token", "")
            if not access_token:
                raise OIDCError("The identity provider returned no identity token.")
            if not doc.get("userinfo_endpoint"):
                raise OIDCError("The identity provider publishes no userinfo endpoint.")
            userinfo = client.get(
                doc["userinfo_endpoint"],
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if userinfo.status_code >= 400:
                raise OIDCError(
                    "The identity provider would not say who signed in "
                    f"({userinfo.status_code})."
                )
            return userinfo.json()
    except OIDCError:
        raise
    except Exception as exc:
        raise OIDCError(f"The sign-in could not be completed: {exc}") from exc


# =============================================================================
# Linking a verified identity to a local account
# =============================================================================

def _normalise_username(value: str) -> str:
    cleaned = "".join(ch for ch in (value or "").strip() if ch.isalnum() or ch in "._-")
    return cleaned[:64]


def _by_subject(subject: str) -> dict | None:
    if not subject:
        return None
    with db_conn() as conn:
        # Named columns, as core.auth's lookups do; a bare tuple will not dict().
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id, username, role, force_password_change, oidc_subject"
            " FROM users WHERE oidc_subject = ?",
            (subject,),
        ).fetchone()
    return dict(row) if row else None


def _remember_subject(user_id: str, subject: str) -> None:
    if not subject:
        return
    with db_conn() as conn:
        conn.execute("UPDATE users SET oidc_subject = ? WHERE id = ?", (subject, user_id))
        conn.commit()


def _link_existing(user: dict, subject: str) -> dict:
    """Tie `subject` to a local account, refusing to steal it from another identity."""
    existing = (user.get("oidc_subject") or "").strip()
    if existing and subject and existing != subject:
        # The account already belongs to a different provider identity. Relinking
        # it would hand that person's history and role to whoever is signing in now.
        raise OIDCError("That account is already linked to a different identity.")
    if subject and not existing:
        _remember_subject(user["id"], subject)
    return user


def _check_allowed(claims: dict) -> None:
    """The email allow list, applied to sign-ins and links alike."""
    if not OIDC_ALLOWED_EMAILS:
        return
    email = (claims.get("email") or "").strip().lower()
    # A provider that lets people type an address without proving they own it
    # makes the allow-list decoration, so an unverified email is not enough.
    if claims.get("email_verified") is not True or email not in OIDC_ALLOWED_EMAILS:
        raise OIDCError("This account is not allowed to sign in here.")


def link_to_user(claims: dict, user_id: str) -> dict:
    """Link a verified identity to an account that started the link signed in.

    The safe way in for an existing account: the person proved they own the local
    account (a live session) and the identity (the round trip) in one go, so no
    env var has to guess which is which.
    """
    _check_allowed(claims)
    subject = (claims.get("sub") or "").strip()
    if not subject:
        raise OIDCError("The identity provider did not say who signed in.")
    user = get_user_by_id(user_id)
    if not user:
        raise OIDCError("The account that started this link no longer exists.")
    other = _by_subject(subject)
    if other and other["id"] != user_id:
        raise OIDCError(
            f"That identity is already linked to the account '{other['username']}'. "
            "Unlink it there first."
        )
    existing = (user.get("oidc_subject") or "").strip()
    if existing and existing != subject:
        raise OIDCError(
            "This account is already linked to a different identity. Unlink it first."
        )
    return _link_existing(user, subject)


def unlink_user(user_id: str) -> None:
    """Forget the identity an account is linked to. The account itself stays."""
    with db_conn() as conn:
        conn.execute("UPDATE users SET oidc_subject = NULL WHERE id = ?", (user_id,))
        conn.commit()


def is_linked(user_id: str) -> bool:
    with db_conn() as conn:
        row = conn.execute(
            "SELECT oidc_subject FROM users WHERE id = ?", (user_id,)
        ).fetchone()
    return bool(row and row[0])


def resolve_local_user(claims: dict) -> dict:
    """The local account this verified identity signs in as.

    Order: a subject we have seen before (however it was linked), then the pinned
    OIDC_LINK_USERNAME, then (only if OIDC_MATCH_BY_CLAIM is on) the configured
    username claim, then (only if explicitly enabled) a fresh account. Anything
    else is refused by name, because silently creating an account that owns no
    history reads to the user as a broken login.

    The pin and the claim match bind an account to whoever turns up first, which
    on a provider shared with other people is a race nobody should be running. So
    both are skipped unless OIDC_ALLOWED_EMAILS says who may turn up at all. An
    identity they linked before keeps working either way; it is matched by subject.
    """
    _check_allowed(claims)
    email = (claims.get("email") or "").strip().lower()
    subject = (claims.get("sub") or "").strip()
    env_linking = bool(OIDC_ALLOWED_EMAILS)

    user = _by_subject(subject)
    if user:
        return user

    if OIDC_LINK_USERNAME and env_linking:
        user = get_user_by_username(OIDC_LINK_USERNAME)
        if not user:
            raise OIDCError(
                f"OIDC_LINK_USERNAME points at '{OIDC_LINK_USERNAME}', "
                "which is not an account on this server."
            )
        return _link_existing(user, subject)

    if OIDC_MATCH_BY_CLAIM and env_linking:
        # Only the configured claim, matched verbatim. Falling back to the email
        # local part would let anyone who can set an unverified address claim
        # "alice" and walk into Alice's account.
        candidate = (claims.get(OIDC_USERNAME_CLAIM) or "").strip()
        if candidate:
            user = get_user_by_username(candidate)
            if user:
                return _link_existing(user, subject)

    if not OIDC_AUTO_CREATE:
        if (OIDC_LINK_USERNAME or OIDC_MATCH_BY_CLAIM) and not env_linking:
            raise OIDCError(
                "No MusicGrabber account is linked to this identity. "
                "OIDC_LINK_USERNAME and OIDC_MATCH_BY_CLAIM need OIDC_ALLOWED_EMAILS set; "
                "or sign in with a password and press Link Single Sign-On in Settings, System."
            )
        raise OIDCError(
            "No MusicGrabber account is linked to this identity. "
            "Sign in with a password and press Link Single Sign-On in Settings, System."
        )

    role = OIDC_DEFAULT_ROLE if OIDC_DEFAULT_ROLE in ("admin", "user", "peon") else "user"
    if role == "admin" and not env_linking:
        # Everyone the provider knows would become an admin here. Not a default
        # anybody means without also saying who they are.
        raise OIDCError(
            "OIDC_DEFAULT_ROLE=admin needs OIDC_ALLOWED_EMAILS set, "
            "or every account on the identity provider becomes an admin here."
        )
    username = _normalise_username(
        (claims.get(OIDC_USERNAME_CLAIM) or "") or (email.split("@", 1)[0] if email else "")
    )
    if not username:
        raise OIDCError("The identity provider did not supply a usable username.")

    # The normalised name is what would be inserted, so look that up rather than
    # trying to create a second row that only differs by punctuation. A hit is
    # refused, never adopted: anyone who can set the username claim could otherwise
    # rename themselves into the admin account. An identity that really owns that
    # account was already matched above by its stored subject.
    existing = get_user_by_username(username)
    if existing:
        raise OIDCError("That username is already taken by another account.")

    # A local password nobody knows: the account exists for SSO, and the owner can
    # still reset it from Users if they ever need a password fallback.
    try:
        create_user(username, secrets.token_urlsafe(32), role)
    except ValueError:
        # Someone claimed the name between the lookup and the insert. Say so as a
        # sign-in failure, not as a 500 from an unhandled database conflict.
        raise OIDCError("That username is already taken by another account.")
    user = get_user_by_username(username)
    if not user:
        raise OIDCError("The account could not be created.")
    _remember_subject(user["id"], subject)
    return user
