# Security Policy

Thanks for taking the time to look at MusicGrabber's security. Genuine reports are
always welcome, and a quiet heads-up before anything goes public is appreciated.

## Reporting a vulnerability

Please **open a confidential issue** on GitLab: start a new issue on the project and
tick **"This issue is confidential"** before you submit, so only the maintainers can
see it.

[New confidential issue](https://gitlab.com/g33kphr33k/musicgrabber/-/issues/new)

If you would rather not use GitLab, email **g33kphr33k@gmail.com** instead. Plain text
is perfect; there is no need to send attachments, and please do not attach or link to
any files, binaries, or tooling.

To save a round of back-and-forth, it helps to include:

- what you found, and roughly how to reproduce or observe it,
- the affected package and version, or the file and line in our own code,
- and what you scanned: the Docker image and which tag (`latest`, `dev`, a version),
  or the source checkout.

You can expect an acknowledgement within a few days. This is a spare-time project, so
please be patient, and assume good faith on both sides.

## Scope

Supported for fixes are the **latest release** and the **`dev`** branch. Older
versions are not patched; the fix will be to upgrade.

MusicGrabber ships as a Docker image built on `python:3.15-slim`, and it carries a
full Debian userland plus ffmpeg, yt-dlp, and a bundled Chromium for the sources that
need a browser. A container scanner will therefore report a long list of CVEs in the
base image and its system libraries. Most of those are inherited from Debian and
Chromium rather than bugs in MusicGrabber itself, and they clear as those projects
ship fixes and we rebuild. Reports about our own code, or about a dependency we can
pin to a fixed version ourselves, are the most useful.

A scan result on its own (a list of CVE IDs from a tool) is a helpful nudge, and we do
run our own scans, but it is not treated as a formal finding unless there is a plausible
way it affects a MusicGrabber deployment. We are glad to explain why something is or is
not exploitable in context.

## Not in scope

- **No bug bounty.** This is a free, self-hosted project with no budget; there is no
  payment, and reports are handled on a best-effort basis.
- Issues that require an attacker to already have admin access to the host or the
  container.
- Running the app wide open on the internet with no `API_KEY` and no accounts. That is
  documented as a poor idea in [the security guide](guide/security.md); lock it down
  first.
