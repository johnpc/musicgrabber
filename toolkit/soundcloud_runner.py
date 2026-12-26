"""Run only SoundCloud's optional plugin, with private output and no key cache.

Executed by the isolated /opt/soundcloud-drm Python, not imported by the app.
The device file and content keys are never part of a published image or API.
"""

import argparse
import json
from pathlib import Path
import re
import sys


def redact(message: str) -> str:
    text = re.sub(r'https?://\S+', '[URL]', str(message))
    text = re.sub(r'(?i)(authorization|oauth_token|access_token)\s*[:=]\s*\S+', r'\1=[redacted]', text)
    return re.sub(r'[A-Za-z0-9_+/=.-]{32,}', '[redacted]', text)


class PrivateLogger:
    def debug(self, message):
        # Upstream uses this channel for content keys as well as progress.
        pass

    def warning(self, message):
        print('WARNING: ' + redact(message), file=sys.stderr)

    def error(self, message):
        print('ERROR: ' + redact(message), file=sys.stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('--check-device')
    parser.add_argument('--device-file')
    # Our option and its value always come first; the rest is yt-dlp's, untouched.
    argv = sys.argv[1:] if argv is None else argv
    args, remaining = parser.parse_args(argv[:2]), argv[2:]
    path = args.check_device or args.device_file
    try:
        from pywidevine.device import Device
        device = Device.load(path) if path else None
        valid = bool(device and device.private_key and device.client_id)
    except Exception:
        valid = False
    if args.check_device:
        print(json.dumps({'valid': valid}))
        return 0 if valid else 1
    if not valid or ';' in str(path) or Path(path).suffix.lower() != '.wvd':
        print('ERROR: Invalid or unreadable SoundCloud device file.', file=sys.stderr)
        return 1

    import yt_dlp
    original = yt_dlp.YoutubeDL

    class PrivateDownloader(original):
        def __init__(self, params=None, *extra, **kwargs):
            options = dict(params or {})
            options.update(logger=PrivateLogger(), cachedir=False)
            super().__init__(options, *extra, **kwargs)

    yt_dlp.YoutubeDL = PrivateDownloader
    options = ['--no-cache-dir', '--allow-unplayable-formats', '--quiet']
    metadata_only = any(flag in remaining for flag in ('--dump-json', '--dump-single-json', '-g', '--get-url'))
    if not metadata_only:
        options += ['--use-postprocessor', f'Mp4Decrypt:when=before_dl;devicepath={path}']
    # Ours go first: after the "--" in remaining they would be read as links.
    yt_dlp.main([*options, *remaining])
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
