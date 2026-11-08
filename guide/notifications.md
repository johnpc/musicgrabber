# Notifications

Get told when downloads complete or fail. Apprise covers Gotify, ntfy, Discord,
Pushover, Slack and about 50 others with one URL; Telegram, email and a generic
webhook are built in too. Configure one or more channels in **Settings,
Notifications** or by environment variable; the same triggers apply to all of them,
and each has a Test button.

<img src="../assets/Notifications.png" alt="Settings, Notifications: Apprise, Telegram, a webhook and email" width="560">

## What triggers a notification

`NOTIFY_ON` takes a comma-separated list:

| Value | Description |
|-------|-------------|
| `singles` | Notify for each individual track download |
| `playlists` | Notify when playlist downloads complete |
| `bulk` | Notify when bulk imports complete |
| `errors` | Notify when a download fails. With cross-source fallback on, that means every source it tried failed; a source that fails and is then rescued by another stays quiet |

Default is `playlists,bulk,errors`: notifications for playlist/bulk completions and
any failures, but not for every single track.

## Apprise

[Apprise](https://github.com/caronc/apprise) reaches most notification services
through a single URL:

```yaml
environment:
  - APPRISE_URL=gotify://your-server/token
  # or: ntfy://your-server/topic
  # or: discord://webhookid/webhooktoken
  # or: pover://user@token
  # or: slack://tokenA/tokenB/tokenC/channel
```

See Apprise's own documentation for the URL format of each service.

## Telegram

1. Create a bot via [@BotFather](https://t.me/BotFather) and copy the token
2. Get your chat ID by messaging [@userinfobot](https://t.me/userinfobot)
3. Build the webhook URL, replacing `{token}` and `{chat_id}`:

```yaml
environment:
  - NOTIFY_ON=playlists,bulk,errors
  - TELEGRAM_WEBHOOK_URL=https://api.telegram.org/bot{token}/sendMessage?chat_id={chat_id}
```

## Email (SMTP)

```yaml
environment:
  - NOTIFY_ON=playlists,bulk,errors
  - SMTP_HOST=smtp.example.com
  - SMTP_PORT=587
  - SMTP_USER=user@example.com
  - SMTP_PASS=password
  - SMTP_FROM=musicgrabber@example.com
  - SMTP_TO=you@example.com
  - SMTP_TLS=true
```

`SMTP_TO` can be a comma-separated list for multiple recipients, and `SMTP_FROM`
defaults to `SMTP_USER`. `SMTP_TLS=true` means STARTTLS, normally on port 587;
implicit TLS on port 465 is not supported. The Settings page can send a test email
using the values currently in the form and reports connection, STARTTLS,
authentication, sender, and recipient failures.

## Generic webhook

Set `WEBHOOK_URL` to any URL, and MusicGrabber sends it a JSON POST. Useful for
custom integrations (Discord bots, Home Assistant, n8n, and so on).

```yaml
environment:
  - WEBHOOK_URL=https://your-endpoint.com/hook
```

A completed single looks like this:

```json
{
  "event": "download.completed",
  "type": "single",
  "title": "Track Title",
  "status": "completed",
  "artist": "Artist Name",
  "source": "youtube"
}
```

`event` is `download.` plus the status, and `type` is the workflow (`single`,
`playlist` or `bulk`). `artist`, `source`, `error`, `track_count`, `failed_count`,
`skipped_count` and `playlist_name` are included when they apply.

## Per-user notifications

On a [multi-user install](security.md), each user sets up their own channels and
triggers in **Settings, Notifications** while signed in as themselves. Channels are
private: a user who has not set their own gets none, rather than the admin's. An
environment variable still overrides everyone's.
