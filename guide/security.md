# Multi-User and Security

MusicGrabber starts as a single-user app with no login, which is fine on a home
network and a poor idea on the open internet. This page covers the two ways to lock
it down (an API key, or user accounts), what each role can do, and what else to know
before exposing it.

## Two modes

| Accounts | Behaviour |
|----------|-----------|
| None or one | **Single-user mode:** no login, unless you set `API_KEY` |
| Two or more | **Multi-user mode:** everyone signs in. Requests use bearer session tokens from `/api/auth/login`; `X-API-Key` still works as an admin fallback for scripts |

Create accounts in **Settings, System, User Management**. Single-user installs need no account unless
you want multi-user mode, and work exactly as before when you don't. Without an API
key, single-user mode is open to anyone who can reach it.

## Roles

| Role | What it can do |
|------|----------------|
| `admin` | Full access, global settings, users, stats reset, and blacklist management |
| `user` | Own queue, watched playlists/artists, album workflows, personal credentials, notifications, and password |
| `peon` | Search, Bulk Import, Artists, Manage (the Download Queue, Save to Device, and Bin), and Watched, plus the player with its playlists (read only). No Settings or Stats, and conversion/source settings are inherited from admin |

Peons get the stripped-back tabs and inherit global conversion and source settings,
for when you want "download this song", not "reconfigure the mothership". They
cannot use track upgrades, the provenance audit or the M3U editor, or clear Queue
history. They can see and play playlists in the player, but not save or add to
them, since a Playlists folder is often shared with everyone else. Single-user installs are admin-equivalent.

Standard users and peons see their own queue and watch lists, not anyone else's.
The library on disk is still one shared library, not a copy per account. Every
account can browse, play, restore, permanently delete files from, and empty its own
bin. Admin status does not make the normal bin endpoints a view into other
accounts' bins; the admin Watch Mismatches panel separately provides actions on
rejected watched-playlist copies as their owner. Which settings each user can set
for themselves is in [Configuration](configuration.md#per-user-settings).

To go back to single-user mode, see
[Troubleshooting](troubleshooting.md#want-to-go-back-to-single-user-mode-after-enabling-multi-user).

## Signing in

`POST /api/auth/login` takes a `username` and `password` and returns a session token,
sent afterwards as `Authorization: Bearer <token>`. The web UI keeps the token in
the browser's local storage; there is no session cookie. Sessions last 30 days, and
signing out ends one. Passwords are stored as bcrypt hashes and must be at least
eight characters.

Login lockout (`LOGIN_MAX_ATTEMPTS`, default 5 attempts within
`LOGIN_ATTEMPT_WINDOW`, then `LOGIN_LOCKOUT_SECONDS` of lockout, both 900 seconds)
counts per username and client address, so a stranger cannot keep your account
locked out, and a locked-out login says how long to wait.

An account an admin has flagged with `force-password-change` signs in to the
change-password screen and nothing else. The server holds it to that too: until the
password is changed, every request except `/api/auth/me`, `/api/auth/password` and
`/api/auth/logout` gets a 403.

### Single sign-on (OIDC)

MusicGrabber can sign people in through an OpenID Connect provider (Pocket ID,
Authentik, Keycloak, Authelia, and the like) as well as with a password. It is off
until `OIDC_ENABLED`, `OIDC_ISSUER` and `OIDC_CLIENT_ID` are set; the variables are
listed under [Security](configuration.md#security). Register a client with the
provider using the callback `https://<your-host>/api/auth/oidc/callback`. A public
client with PKCE is enough; a client secret is only needed if the provider insists.

The password form stays underneath the SSO button, so a provider that is down never
locks you out, and password-only accounts keep working.

Sign-in uses the authorization code flow with PKCE, a nonce, and a state value that
must come back in the same browser that started it. The provider's id_token is
checked for signature, issuer, audience and expiry, and only asymmetric algorithms
are accepted. The new session reaches the page through a one-time HttpOnly cookie
rather than a URL, and from there it is an ordinary bearer session like any other.

**Linking an existing account.** Sign in with its password, open **Settings,
System**, and press **Link Single Sign-On**. You go to the provider and back, and
from then on the SSO button signs you in to that account. **Unlink** undoes it; you
then need the password again. An admin sees an **SSO** badge beside linked accounts
in Users, and **Unlink SSO** frees one whose identity was recreated at the provider.
An account made by SSO has a password nobody knows, so before unlinking it, an admin
should set one.

Which local account a sign-in becomes is deliberately conservative:

1. An account that identity is already linked to, remembered by the provider's
   stable subject id. However it was linked, this always comes first.
2. `OIDC_LINK_USERNAME`, if set and `OIDC_ALLOWED_EMAILS` is set too. The first
   identity to use it is bound to it.
3. A username match on `OIDC_USERNAME_CLAIM`, only if `OIDC_MATCH_BY_CLAIM` is on
   and `OIDC_ALLOWED_EMAILS` is set.
4. A new account, only if `OIDC_AUTO_CREATE` is on. It never adopts an existing one.

Anything else is refused by name rather than given an empty account, and an account
already tied to one identity is never handed to another. Roles stay local: nothing
the provider says makes anyone an admin.

> **Why steps 2 and 3 need an allow list:** both bind an account to whoever turns up
> first. On a provider with other people on it (the family Authentik, say) that is
> a race with your account as the prize. Without `OIDC_ALLOWED_EMAILS` they link
> nobody new, though an identity they linked before keeps working. The Link button
> needs neither. For the same reason, `OIDC_DEFAULT_ROLE=admin` is refused without
> an allow list.

**From the Native player.** The [player](player.md#signing-in-from-the-player) has
its own sign-in, with the same SSO button, because an app installed on an iPad or
iPhone cannot see Safari's sign-in. A sign-in started there comes back to the player
rather than the main app. Where it may come back to is a fixed list of the app's own
pages (the player is the only entry), read by name from a short-lived HttpOnly
cookie, so it is no way to send someone to an address of an attacker's choosing.
Single sign-on from an installed iPad or iPhone app is not yet confirmed to work:
the provider's pages may open outside the app and leave the session in Safari.
The password form always works there.

Behind a reverse proxy, set `TRUSTED_PROXIES` so `X-Forwarded-Proto` is believed, or
set `OIDC_REDIRECT_URI`. Without one of them the callback is built as `http://`,
which a provider expecting `https://` refuses. To turn it off again, set
`OIDC_ENABLED=false` and restart: the button disappears, the routes answer 404, and
nothing is deleted.

### Downloads and playback in the browser

For browser-native file downloads in multi-user mode, the frontend asks
`/api/auth/download-token` for a short-lived, single-use download token. The old
`?api_key=` download trick is disabled by default because URLs end up in logs,
browser history, proxy access logs, and other places secrets should not be having a
wander. Set `ALLOW_API_KEY_QUERY_PARAM=true` only if you need backwards
compatibility.

Browser audio playback in multi-user mode uses `POST /api/auth/stream-token` to set
a reusable `musicgrabber_playback` cookie. It is HttpOnly, SameSite Strict,
restricted to the application's `/api` path (including `ROOT_PATH`), and Secure when
MusicGrabber sees HTTPS directly or through a trusted proxy. It expires after five
minutes at most; the UI renews it during playback so long tracks and seeking keep
working. The response contains only `expires_in`, with `Cache-Control: no-store`.
Playback cookies authorise only audio GET/HEAD requests (and the player's cover art,
which a phone's lock screen fetches just as headerlessly), and each stream route still
applies its ownership checks; the player's will only serve files the library index
holds for that account. They do not authorise downloads or other API calls.
Player audio responses disable HTTP caching. When you save a track for offline
playback, the app keeps its copy in browser storage under the current account.

The [player](player.md) pages (`/player` and `/player2`) have a Content Security
Policy that differs from the rest: `script-src` adds `'wasm-unsafe-eval'`, which lets
Milkdrop compile its visualiser presets to WebAssembly and permits nothing else.
Signing out revokes the browser's current playback cookie; changing a password
revokes all of that account's playback cookies. `?stream_token=` is no longer
accepted. API clients should continue sending Bearer or `X-API-Key` headers.

### Casting

When MG Player, the Android app, casts to a speaker or TV (DLNA/UPnP), the speaker
fetches the audio itself and cannot send a login. The app asks for a cast link
(`POST /api/player/cast-link`), an address whose path holds a random 256-bit token, and
hands that over instead. A cast link plays one track from the asking account's library,
read only, for six hours at most, and the app revokes its links when casting stops.
It is still a secret in a URL, so it can turn up in a reverse proxy's access log;
the tight scope is what makes that acceptable. Cast links are plain HTTP on a typical
home network, like the speaker itself, and anyone who can see the link can play that
one track until it expires.

## API key

Enable API key authentication by setting a key in the Settings tab or via
environment variable:

```yaml
environment:
  - API_KEY=your-secret-key-here
```

When enabled:
- Single-user API requests require the `X-API-Key` header
- In multi-user mode, normal browser/API clients should use `Authorization: Bearer <session-token>`
- `X-API-Key` remains available for automation and is treated as admin access
- Rate limiting applies: 200 requests per minute per IP address (the real client's, when it comes through a proxy listed in `TRUSTED_PROXIES`)

**Setting up:**

1. Go to Settings, System, Security
2. Enter an API key (any string you choose)
3. Save settings
4. The browser will prompt you for the key

**Environment variable override:** if `API_KEY` is set in the environment, it
overrides the database value and cannot be changed via the UI.

**curl examples:**

```bash
# API key mode
curl -H "X-API-Key: your-secret-key-here" http://localhost:38274/api/jobs

# Session mode
TOKEN=$(curl -s -X POST http://localhost:38274/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username":"karl","password":"your-password"}' | jq -r .token)

curl -H "Authorization: Bearer $TOKEN" http://localhost:38274/api/jobs
```

## Putting it on the internet

- For external access, use HTTPS through a reverse proxy, and consider additional authentication in front (Caddy, nginx, Authelia); see [Networking](networking.md)
- A proxy in another container must be listed in `TRUSTED_PROXIES`, or every visitor shares one rate-limit bucket and one lockout; see [Networking](networking.md#tell-musicgrabber-which-proxy-to-believe)
- `HTTPS_ONLY=true` rejects requests MusicGrabber sees as plain HTTP; switch it on only once the proxy's forwarded headers are trusted. HSTS (`HSTS_MAX_AGE`) is sent on HTTPS responses
- The API allows triggering downloads and file operations, so treat access as administrative
- Rate limiting helps prevent abuse but isn't a substitute for proper access control

## What MusicGrabber does to protect itself

- Download and preview URLs are checked against a per-source hostname allowlist before MusicGrabber fetches them, so a request can't redirect the server into fetching an arbitrary internal address. Long-form splitting accepts only a YouTube video link, and playlist imports only a YouTube playlist link; both are rebuilt from the video and playlist IDs before yt-dlp sees them
- Passwords, tokens, cookies, and notification URLs (Telegram, Apprise, webhook) come back from `GET /api/settings` masked; type a new value to replace one
- The Auto-Import Copy Folder (`auto_import_dir`) sits outside the library and overwrites same-named files, so only an admin can set it
- The web UI sends an enforced Content-Security-Policy: JavaScript comes from the app itself, inline scripts and HTML event handlers are blocked, and plugins, framing and base-URL changes are blocked. Inline styles remain allowed for the existing layouts; HTTPS artwork and audio previews remain allowed. Font Awesome CSS/fonts use cdnjs. The built-in `/docs` and `/redoc` API viewers are public page shells, like the main page, and separately allow their jsDelivr assets; they carry no inline script, and fetch the schema (`/openapi.json`, which still needs a login) with this browser's own login. ReDoc also permits its Blob worker for schema parsing. See [MDN's script-src reference](https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Content-Security-Policy/script-src)
- Custom playlist/Singles/Playlists/Albums folder paths are rejected if they resolve outside your configured music directory, `..` included. The M3U editor also refuses symlinked files and parent folders, including the configured library root, and leaves them out of its file list
- The trash bin is per-account on multi-user installs; nobody can browse, restore, or empty another user's bin. Single-user installs and the `X-API-Key` identity use a bin of their own (`/data/.trash/_shared`), so a script emptying the bin only ever empties that one
- Delete, tag editing and renaming only act on the file MusicGrabber recorded for that download. If it has since moved, nothing else that happens to share its name is touched
- Before login, `/api/config` only says what the login screen needs; the music path and listen address wait until you are signed in
- Test buttons that make the server reach out (Apprise, email, cookies) are refused to peons, and the saved SMTP password is only ever used for the saved mail server, login and recipient. Change any of them and the password has to be typed again
- Each account connects its own ListenBrainz or Last.fm. Personal credentials are masked and stay within that account, and personal environment variables apply in single-user mode. Peons cannot connect either service. Last.fm approval happens on last.fm and MusicGrabber stores the resulting session key. ListenBrainz Test uses the saved server for the saved token. Admins can test a new address before saving by providing a token for it
- Amazon Music links are only accepted from Amazon's own storefronts, since the server opens them in its own browser
- Every route that is not the page, the login, or the login screen's config asks who you are; a test fails the build if a new one forgets
- Each build is scanned: static analysis of the code on every push, and the finished image checked for known vulnerabilities (fixable HIGH and CRITICAL ones fail it) before a release. What is left in a scan is mostly Debian packages Debian has not patched yet, which clear as it does and the image is rebuilt
- The application runs unprivileged, as UID/GID `1000:1000` unless you choose otherwise; see [Container user and file ownership](installation.md#container-user-and-file-ownership)

## SoundCloud device files

The optional `.wvd` is a private runtime file, not part of the distributed image.
Keep it under the private configuration/data mount, or mount it read-only and set
its container path. It must be readable by the runtime user, and must stay outside
served music and static folders. Settings exposes the path to admins only, never
the device contents. There is no device upload or download API.

Device files are excluded from Git and Docker build contexts. The SoundCloud
helper suppresses content-key logging and disables its disk cache. Host and Docker
administrators, and the process using the device, can still read it. Data-volume
backups may include the file and need the same protection. See
[SoundCloud setup](integrations.md#soundcloud-protected-downloads).

## Reporting a vulnerability

Found something? Please open a confidential issue on GitLab rather than a public one; the steps, what to include, and what is in scope are in [SECURITY.md](../SECURITY.md).
