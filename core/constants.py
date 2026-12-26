"""
MusicGrabber - Application Constants

All shared constants in one place for easy tuning.
"""

import os
from pathlib import Path

VERSION = "4.8.0"


def _normalise_root_path(value: str) -> str:
    value = (value or "").strip()
    if not value or value == "/":
        return ""
    return "/" + value.strip("/")

# Timeout values (in seconds)
TIMEOUT_YTDLP_INFO = 30          # Getting video/playlist info
TIMEOUT_YTDLP_SEARCH = 30        # Search queries
# Wall-clock ceiling for a whole multi-source search. Fast sources finish in a
# second or two; this stops one limping source
# from holding the entire response hostage. Stragglers are abandoned, not awaited.
# Set generously enough to let Monochrome's lossless ladder finish on a bad day
# (direct lookup down, on the slow fallback) rather than silently dropping the one
# source that actually serves FLAC. The proper fix for the wait is a progress UI.
SEARCH_ALL_DEADLINE = int(os.getenv("SEARCH_ALL_DEADLINE", "30"))  # Multi-source search collection deadline
# Each provider has one admission slot, so two searches wanting the same source
# at the same moment means one waits. How long it is prepared to wait depends
# entirely on who is asking: a user watching a spinner would rather have results
# a moment late than an error, while a bulk import has nobody watching at all and
# would much rather wait than lose a track for good. Both sit comfortably inside
# SEARCH_ALL_DEADLINE, since a source that spends the whole deadline queueing
# would be reported as timed out and contribute nothing anyway.
# Measured rather than guessed: a YouTube search takes ~2.5s on an idle box but
# 5 to 7s under any real load, so the original 5s was almost exactly one search
# long and amounted to a coin toss. A wait has to comfortably outlast the search
# in front of it or it may as well not be a wait at all. Results a few seconds
# late beat an error every time; the user only ever waits when something else is
# genuinely running.
SEARCH_SLOT_WAIT_INTERACTIVE = float(os.getenv("SEARCH_SLOT_WAIT_INTERACTIVE", "15"))
SEARCH_SLOT_WAIT_AUTOMATED = float(os.getenv("SEARCH_SLOT_WAIT_AUTOMATED", "15"))
TIMEOUT_YTDLP_DOWNLOAD = int(os.getenv("TIMEOUT_YTDLP_DOWNLOAD", "300"))  # Downloading a track (5 minutes)
# Getting a preview URL. yt-dlp now solves YouTube's player challenge through
# Deno, which is a few seconds when the answer is cached and rather more when
# YouTube has just shipped a new player. 15s sat right on that boundary and
# turned a slow resolve into a 504.
TIMEOUT_YTDLP_PREVIEW = int(os.getenv("TIMEOUT_YTDLP_PREVIEW", "30"))
TIMEOUT_YTDLP_PLAYLIST = 60      # Getting playlist contents
TIMEOUT_FFMPEG_CONVERT = int(os.getenv("TIMEOUT_FFMPEG_CONVERT", "120"))  # Converting audio formats

# Long-form YouTube splitting (DJ mixes, "CD1/CD2" compilation uploads, etc.)
LONGFORM_SPLIT_THRESHOLD_SECONDS = 720  # 12 minutes; videos shorter than this aren't split candidates
TIMEOUT_YTDLP_COMMENTS = 45      # Bounded comment fetch when hunting for a cue sheet
TIMEOUT_LONGFORM_DOWNLOAD = 900  # Audio-only download of a long mix wants more headroom than a normal track

# Loudness normalisation (EBU R128, two-pass ffmpeg loudnorm; lossy web sources only).
# -14 LUFS is what Spotify and YouTube level to, so normalised grabs sit comfortably
# next to streamed stuff instead of alternating between whisper and jet engine.
LOUDNORM_TARGET_I = float(os.getenv("LOUDNORM_TARGET_I", "-14.0"))     # Integrated loudness target (LUFS)
LOUDNORM_TARGET_TP = float(os.getenv("LOUDNORM_TARGET_TP", "-1.0"))    # True-peak ceiling (dBTP)
LOUDNORM_TARGET_LRA = float(os.getenv("LOUDNORM_TARGET_LRA", "11.0"))  # Loudness range target (LU)
LOUDNORM_SKIP_DELTA_LU = float(os.getenv("LOUDNORM_SKIP_DELTA_LU", "1.0"))  # Already this close to target? Skip the re-encode
TIMEOUT_LOUDNORM = int(os.getenv("TIMEOUT_LOUDNORM", "180"))  # Per loudnorm ffmpeg pass

# ReplayGain 2.0. Tags only: we measure the file and write the numbers, then the
# player decides what to do about it. The audio itself is never re-encoded, which
# is the entire point of preferring this to baked-in normalisation.
# The spec's reference is -18 LUFS; -14 would make everything quieter than the
# rest of the world expects, so resist the temptation to match LOUDNORM_TARGET_I.
REPLAYGAIN_REFERENCE_LUFS = float(os.getenv("REPLAYGAIN_REFERENCE_LUFS", "-18.0"))
REPLAYGAIN_MAX_ALBUM_TRACKS = int(os.getenv("REPLAYGAIN_MAX_ALBUM_TRACKS", "60"))  # Sanity cap on the album pass

# Shared quality tiers, higher == better. Used by the upgrades scanner (which
# tiers files on disk) and by the search results filter (which tiers what a
# source claims it will give us). One scale, so "320 or better" means the same
# thing in both places. Lossless is one flat tier on purpose: a FLAC is a FLAC,
# and we never "upgrade" one lossless wrapper into another.
TIER_UNKNOWN = 0     # Source declined to say; not the same as "bad"
TIER_LOSSY_128 = 1
TIER_LOSSY_192 = 2
TIER_LOSSY_256 = 3
TIER_LOSSY_320 = 4
TIER_LOSSLESS = 5


def kbps_to_tier(kbps: int) -> int:
    """Bucket an effective average bitrate into a lossy tier."""
    if kbps >= 300:
        return TIER_LOSSY_320
    if kbps >= 240:
        return TIER_LOSSY_256
    if kbps >= 170:
        return TIER_LOSSY_192
    return TIER_LOSSY_128
TIMEOUT_HTTP_REQUEST = 10        # MusicBrainz, LRClib, Navidrome API calls
TIMEOUT_HTTP_SPOTIFY = 30        # Spotify embed fetch
SPOTIFY_EMBED_MAX_ATTEMPTS = 3   # Spotify's embed edge throws transient 502/503/504s; retry before giving up
SPOTIFY_EMBED_RETRY_BACKOFF = 1.5  # Seconds, multiplied by attempt number for a simple linear backoff

# Tidal's embed player now server-renders only the first 50 tracks, so we read
# playlists from the public API instead. The token below is lifted from the
# embed's own JS bundle; if Tidal ever rotates it we re-scrape it on a 401.
TIDAL_API_BASE = "https://api.tidal.com/v1"
TIDAL_API_TOKEN = "TPIsV0A9lyiqKl9u"   # Public embed-player token, not a credential
# Zarz tries these for catalogue lookups. Keep the newest working token first.
TIDAL_API_TOKENS = ("CzET4vdadNUFQ5JU", TIDAL_API_TOKEN, "49YxDN9a2aFV6RTG")
TIDAL_API_PAGE_SIZE = 100              # Tidal 400s on anything larger; it is not negotiable
TIDAL_API_COUNTRY = "GB"               # Required param; totals are the same whichever you pick
# Tidal's developer API searches the catalogue with credentials for a registered app.
TIDAL_CATALOGUE_URL = "https://openapi.tidal.com/v2"
TIDAL_AUTH_URL = "https://auth.tidal.com/v1/oauth2/token"
TIDAL_CLIENT_ID = os.getenv("TIDAL_CLIENT_ID", "").strip()
TIDAL_CLIENT_SECRET = os.getenv("TIDAL_CLIENT_SECRET", "").strip()
TIDAL_AUTH_RETRY_DELAY = 60  # Seconds before trying again after a failed grant
TIMEOUT_SLSKD_SEARCH = 12        # Soulseek search polling
TIMEOUT_SLSKD_ALBUM_SEARCH = 30  # Album folder search: more peers worth hearing from than for one track
SLSKD_STOP_GRACE = 5             # A search stopped at its deadline files its responses in about a second; this is the most we wait
SLSKD_EMPTY_RETRY_DELAY = 1      # Pause before a single retry when Soulseek comes back empty (its distributed search is moody)
TIMEOUT_SLSKD_DOWNLOAD = 600     # Soulseek download (10 minutes)
TIMEOUT_SLSKD_API = 30           # slskd API calls
TIMEOUT_PROWLARR_SEARCH = 30     # Prowlarr asks every indexer; two Usenet ones answer in 2-4s
TIMEOUT_PROWLARR_API = 15        # Prowlarr's other calls (grab, status, download clients)
TIMEOUT_SABNZBD_API = 10         # SABnzbd API calls
PROWLARR_MAX_ATTEMPTS = 3        # Releases tried before an album moves on to the other sources
PROWLARR_GRAB_APPEAR_SECONDS = 60  # How long a grab gets to turn up in SABnzbd's queue
PROWLARR_POLL_SECONDS = 2        # How often a release download is checked on
# A release that has not finished in this long is given up on. SABnzbd fails a
# hopeless post in seconds, so this only catches a paused queue or a dead mount.
TIMEOUT_PROWLARR_DOWNLOAD = int(os.getenv("TIMEOUT_PROWLARR_DOWNLOAD", "3600"))
# More than this share of the album's tracks must be in a release for it to be
# the album at all. A quarter missing means the wrong edition, or the wrong record.
# A release named after a single track is taken for its single (or EP, or CD
# single) if its name says so, or failing that if it is no bigger than this: a
# 1997 CD single in FLAC runs to 127 MB, a FLAC album named after its title
# track to several hundred.
PROWLARR_SINGLE_MAX_MB = 150
PROWLARR_MIN_TRACK_SHARE = 0.75
TIMEOUT_QBITTORRENT_API = 10     # qBittorrent API calls
TORRENT_POLL_SECONDS = 10        # How often a torrent is checked on; they move slower than Usenet
# When a torrent is given up on (and left running in qBittorrent, never removed).
# A swarm that is dead gives up sooner than one that is merely slow.
TORRENT_METADATA_MINUTES = 10    # Nobody answered the magnet with what the torrent holds
TORRENT_STALL_MINUTES = 20       # Nothing received for this long
TORRENT_INCOMPLETE_SWARM_MINUTES = 20  # Nobody it can see has a whole copy, so it can never finish
TORRENT_MAX_HOURS = 3            # However it is going: an album is not a week-long project
TIMEOUT_SPOTIFY_BROWSER = 180    # Headless browser base/floor timeout (3 minutes)
SPOTIFY_BROWSER_STALL_SECONDS = 30  # No-progress cutoff while scrolling long Spotify playlists
# Spotify's public page is now a JS shell with no server-rendered track count, so we
# can no longer size the browser timeout up front from a cheap HTTP fetch. Instead the
# headless browser reads the real count from the rendered DOM and uses it as the scroll
# completion target. The outer subprocess timeout is a generous ceiling; the browser
# self-terminates (target reached, scroll stalled, or its own deadline) and returns
# whatever it has, so a huge playlist yields partial results instead of being hard-killed
# and silently falling back to the truncated 100-track embed.
SPOTIFY_BROWSER_MAX_SECONDS = 1500       # Generous ceiling for very large playlists (~25 min)
SPOTIFY_BROWSER_SECONDS_PER_TRACK = 0.12 # Per-track time estimate when the count is known
SPOTIFY_BROWSER_BASE_OVERHEAD = 120      # Fixed startup/page-load overhead in the estimate
SPOTIFY_BROWSER_DEADLINE_BUFFER = 15     # Browser bows out this many seconds before the hard kill
TIMEOUT_AMAZON_BROWSER = 180     # Amazon Music playlist scraping (3 minutes)
TIMEOUT_AMAZON_ALBUM_BROWSER = 90  # Amazon Music album naming; only needs a page title
TIMEOUT_OFFICIAL_CHARTS_BROWSER = 90  # One UK Official Charts page in SeleniumBase (about 7s when well)
TIMEOUT_QOBUZ_BROWSER = 90  # One Qobuz share page in SeleniumBase, for a playlist's name (about 5s when well)
TIMEOUT_BEATPORT_BROWSER = 90  # One Beatport page in SeleniumBase, past Cloudflare's challenge (about 10s when well)
TIMEOUT_FEED_FETCH = 20  # One RSS or Atom feed; KUTX's is 600 KB of WordPress, so not 10s
FEED_MAX_BYTES = 10 * 1024 * 1024  # A feed bigger than this is not a feed we want to read
AMAZON_ALBUM_TITLE_WAIT = 45     # How long the album script waits for Amazon to name the page
TIMEOUT_FPCALC = 30              # Audio fingerprinting via fpcalc
TIMEOUT_ZVU4NO_SEARCH = 15       # zvu4no HTML search
TIMEOUT_ZVU4NO_DOWNLOAD = int(os.getenv("TIMEOUT_ZVU4NO_DOWNLOAD", "120"))  # zvu4no direct MP3 stream
TIMEOUT_JIOSAAVN_SEARCH = 15     # JioSaavn api.php search
TIMEOUT_JIOSAAVN_DOWNLOAD = int(os.getenv("TIMEOUT_JIOSAAVN_DOWNLOAD", "120"))  # JioSaavn direct AAC stream
TIMEOUT_SOUNDCLOUD_SEARCH = 15   # SoundCloud api-v2 search, and each page fetched hunting its client_id
TIMEOUT_MONOCHROME_SEARCH = 15   # Monochrome catalogue search and stream resolution
TIMEOUT_MONOCHROME_DOWNLOAD = int(os.getenv("TIMEOUT_MONOCHROME_DOWNLOAD", "300"))  # Monochrome audio download
TIMEOUT_MONOCHROME_TRANSFER_IDLE = 30  # Seconds with no response data before allowing a retry
MONOCHROME_TRANSFER_ATTEMPTS = 8  # Beyond three attempts, require another MiB of resumable progress
MONOCHROME_SPEED_WINDOW = 20  # Seconds of body data before judging a slow connection
# The health probe pulls this much audio and wants it inside the deadline. A
# search answering proves nothing about audio: on 2026-10-04 searches were fine
# while every download crawled at 12 KB/s and was cut off at 38 seconds.
MONOCHROME_STREAM_PROBE_BYTES = 1024 * 1024
TIMEOUT_MONOCHROME_STREAM_PROBE = 15
STALE_JOB_TIMEOUT = 900          # Mark downloading/queued jobs as failed after 15 minutes
STALE_JOB_CHECK_INTERVAL = 120   # Check for stale jobs every 2 minutes

# Bulk imports run for as long as they need, so they get judged on a progress
# heartbeat rather than a wall clock. An hour of complete silence means the
# worker thread has died; the import itself is fine and can be picked back up.
STALE_BULK_IMPORT_TIMEOUT = int(os.getenv("STALE_BULK_IMPORT_TIMEOUT", "3600"))
# How many times an import may be brought back to life before we accept it is
# never going to finish. Counts restarts too: whatever killed it, three goes is
# plenty, and an unbounded retry is just a slow-motion infinite loop.
STALE_BULK_IMPORT_MAX_RESUMES = int(os.getenv("STALE_BULK_IMPORT_MAX_RESUMES", "3"))
# Past this age we stop trying to be helpful. Resuming a months-old import means
# downloading a pile of music you had almost certainly stopped waiting for.
STALE_BULK_IMPORT_ABANDON_AFTER = int(os.getenv("STALE_BULK_IMPORT_ABANDON_AFTER", str(7 * 24 * 3600)))

# Long-form splits don't resume mid-cut (unlike bulk imports); a quiet one just
# gets marked failed once its heartbeat goes stale for this long.
STALE_LONGFORM_SPLIT_TIMEOUT = int(os.getenv("STALE_LONGFORM_SPLIT_TIMEOUT", "3600"))

# SQLite locking. busy_timeout is how long sqlite itself will queue behind
# another writer before giving up; the retry settings are our own second chance
# on top of that, for the cases sqlite refuses to wait for at all (a stale WAL
# snapshot fails instantly, no queueing involved).
DB_BUSY_TIMEOUT_MS = int(os.getenv("DB_BUSY_TIMEOUT_MS", "10000"))
DB_LOCK_RETRY_ATTEMPTS = 4       # Total tries per statement, including the first
DB_LOCK_RETRY_DELAY = 0.2        # First backoff pause in seconds, doubling thereafter
DB_LOCK_RETRY_MAX_DELAY = 1.5    # Ceiling for that doubling, so we never nap for ages
LIBRARY_RECONCILE_INTERVAL = int(os.getenv("LIBRARY_RECONCILE_INTERVAL", "1800"))  # Reconcile deleted/renamed files every 30 minutes

# Bulk import settings
BULK_IMPORT_SEARCH_DELAY = 1.0           # Seconds between searches (be courteous to all sources)
# Before an import searches anything it asks the library about every track
# (GitLab #109). The local check is disk work and Navidrome an HTTP call each,
# so a few at a time, as a watched playlist's refresh does.
BULK_IMPORT_LIBRARY_CHECK_WORKERS = 6
# An empty search is very often a wobble rather than a verdict: a second import
# holding the per-source admission slot, a proxy having a moment, a provider
# rate-limiting us. Give the track a few goes before writing it off, because a
# track marked 'failed' is never looked at again.
BULK_IMPORT_SEARCH_ATTEMPTS = 3          # Total tries per track, including the first
BULK_IMPORT_SEARCH_RETRY_DELAY = 4.0     # First backoff pause in seconds, doubling thereafter
BULK_IMPORT_SEARCH_RETRY_MAX_DELAY = 30.0  # Ceiling for that doubling; an album shouldn't take all afternoon

# Playlist creation
PLAYLIST_WAIT_MAX = 3600         # Max seconds to wait for downloads to complete (1 hour)
PLAYLIST_WAIT_INTERVAL = 10      # Seconds between completion checks

# Search and results
YOUTUBE_SEARCH_MULTIPLIER = 3    # Fetch N times more results than requested for scoring
YOUTUBE_SEARCH_MIN_FETCH = 30    # Minimum results to fetch for scoring
SOUNDCLOUD_SEARCH_MULTIPLIER = 2 # Less noise on SoundCloud, so fewer extras needed
SOUNDCLOUD_SEARCH_MIN_FETCH = 15 # Minimum results to fetch for scoring
SLSKD_MAX_RESULTS = 20           # Max Soulseek results to return
SEARCH_MAX_PER_SOURCE = 4        # Baseline contribution cap for an "All" search; sparse source sets can expand to fill the requested page
SEARCH_MAX_PER_SOURCE_YOUTUBE = 6
SEARCH_MAX_PER_SOURCE_SOUNDCLOUD = 4
SEARCH_MAX_PER_SOURCE_ZVU4NO = 4
SEARCH_MAX_PER_SOURCE_JIOSAAVN = 4
SEARCH_MAX_PER_SOURCE_SOULSEEK = 6
SEARCH_MAX_PER_SOURCE_MONOCHROME = 6
SEARCH_MAX_PER_SOURCE_ZARZ = 6

# Zarz's public Tidal extension protocol. The scope is the provider contract's
# version, not MusicGrabber's version; the gateway binds sessions to it.
ZARZ_API_URL = "https://api.zarz.moe/v2"
ZARZ_SESSION_SCOPE = "tidal-web@1.2.5"
TIMEOUT_ZARZ_HTTP = 30
TIMEOUT_ZARZ_AUTH = 75
TIMEOUT_ZARZ_DOWNLOAD = 180
TIMEOUT_TIDAL_API_SEARCH = 3
TIMEOUT_TIDAL_BROWSER_SEARCH = 12
ZARZ_AUTH_BACKOFF = 300
ZARZ_PROVIDER_RETRY_DELAY = 10
ZARZ_REFRESH_SKEW = 3600
SOURCE_KEEPALIVE_INTERVAL = 900   # How often a verified session (Zarz) is offered a refresh; it refreshes only near expiry
ZARZ_MAX_SEGMENTS = 2000
ZARZ_SEGMENT_CONCURRENCY = 4
# A search typed into the Tracks box also opens the searched artist's albums,
# since Tidal's track search leaves some releases out. These are Tidal catalogue
# requests (api.tidal.com), never the Zarz gateway, and they cost on top of the
# one search request, so they are rationed: this many albums at most, one after
# another, each album's track list kept for the life of the process, and a 429
# switches the extra requests off for the cool-down. Automated searches (bulk,
# fallback, upgrades) never make them.
ZARZ_SEARCH_ALBUMS_MAX = 3
ZARZ_SEARCH_ALBUMS_COOLDOWN = 600
ZARZ_SEARCH_ALBUMS_TIMEOUT = 8   # Per album; a slow one ends the lookups, so the search never risks a timeout strike
ZARZ_ALBUM_TRACKS_CACHE = 512

# Amazon Music rides the same Zarz gateway as Tidal, but the gateway binds a
# session to the provider contract's own scope, so Amazon carries its own
# session, verification and cooldowns (toolkit/zarz_amazon_session.py). The
# provider alias is what /tickets and /dl are keyed by; the scope is the
# amazon-music extension's manifest version, not MusicGrabber's.
ZARZ_AMAZON_SCOPE = "amzn@2.3.12"
ZARZ_AMAZON_PROVIDER = "amazeamazeamaze"
SEARCH_MAX_PER_SOURCE_AMAZON = 6
AMAZON_MUSIC_URL = "https://music.amazon.com"
AMAZON_CATALOGUE_URL = "https://na.mesk.skill.music.a2z.com/api"
AMAZON_CATALOGUE_TIMEOUT = 5
AMAZON_CATALOGUE_SESSION_SECONDS = 900
AMAZON_PREVIEW_LENGTH_SLACK = 2  # Seconds an Apple clip's track may differ from Amazon's and still be the same recording
AMAZON_PREVIEW_NAMED_SLACK = 6  # The same, when its title and artist match exactly: stores trim silence differently, radio edits differ by far more
AMAZON_ALBUM_CACHE_SIZE = 512  # Albums whose track lengths we remember; a few dozen bytes each
AMAZON_MUSIC_HOST_RE = (
    r"music\.amazon\.(?:com|co\.uk|de|fr|it|es|nl|se|pl|ie|ca|com\.mx|com\.br|"
    r"in|co\.jp|com\.au|ae|sa|sg|com\.tr|eg|co\.za)"
)
# A Widevine content key is 16 bytes; the gateway hands it back as 32 hex chars.
AMAZON_KEY_RE = r"^[0-9a-fA-F]{32}$"
# An Amazon Standard Identification Number for a track: B followed by nine more.
AMAZON_ASIN_RE = r"^B[0-9A-Z]{9}$"
# The CDNs Amazon Music's audio is served from; a stream URL off these is refused.
AMAZON_AUDIO_HOSTS = ("cloudfront.net", "media-amazon.com", "amazonaws.com")
AUTOMATED_SEARCH_CACHE_TTL_SECONDS = 900  # Reuse identical bulk/watch searches briefly without keeping direct links stale for long
AUTOMATED_SEARCH_CACHE_MAX_ENTRIES = 500 # Bound the in-memory cache on large libraries
SLSKD_MIN_QUALITY_SCORE = 50     # Minimum quality score to include result
SLSKD_MATCH_CONFIDENCE_FLOOR = float(os.getenv("SLSKD_MATCH_CONFIDENCE_FLOOR", "0.55"))  # 0.0-1.0; reject worse than this
SLSKD_ARTIST_MATCH_FLOOR = 0.85  # How closely a path segment must resemble the searched artist to be believed
SLSKD_ALBUM_FOLDER_SPARE = 1     # Tracks an album folder may lack and still be taken; the track-by-track search finds the rest
SLSKD_PRUNE_MAX_DEPTH = 6        # How far up to sweep empty folders after a move, before we stop being helpful
COPY_HASH_CHUNK_BYTES = 1024 * 1024   # Read size when checking a copied or moved download arrived whole
# Cross-source fallback (source_offline_fallback): a swapped-in candidate must clear
# this confidence bar so we don't "rescue" a dead source by grabbing the wrong song.
# Stricter than the slskd floor on purpose; a silent fail beats a confident wrong track.
FALLBACK_MATCH_CONFIDENCE_FLOOR = float(os.getenv("FALLBACK_MATCH_CONFIDENCE_FLOOR", "0.70"))  # 0.0-1.0
# Search ranking. A word of the query a result cannot account for (usually the
# artist, when a cover answers a free-text search) costs this much, up to the cap.
QUERY_MISSING_WORD_PENALTY = 20
QUERY_MISSING_WORD_CAP = 60
# A result numbered as a different instalment (Vol. 6 for Vol. 4, Part 1 for Part 2).
SEQUENCE_CLASH_PENALTY = 60
# A source that hands over genuine lossless (Zarz, Amazon) earns this on top of
# its label-release bonus, so it outranks the same song in AAC or MP3 320 (+30).
LOSSLESS_SOURCE_BONUS = 40
# Automatic acquisition cycles a watched track gets before refreshes stop
# requeueing it. Each cycle already tries every source, so the fifth failure is
# not bad luck; it needs a human. Retry by hand still has another go.
MAX_AUTO_ACQUISITION_CYCLES = 5
MAX_SEARCH_QUERY_LENGTH = 512    # Max characters allowed in search input
SEARCH_LOG_RETENTION_DAYS = 90   # Keep search analytics for N days

# File handling
MAX_FILENAME_LENGTH = 200        # Maximum characters in sanitised filenames
# NAME_MAX is 255 bytes on ext4 and most Linux/NAS filesystems, and it counts
# bytes, not characters. sanitize_filename caps each part (artist, title) at
# MAX_FILENAME_LENGTH chars, but "Artist - Title" can still combine to well over
# 255 bytes and blow up mid-download with [Errno 36] File name too long. The
# reserve leaves headroom for the extension, yt-dlp's intermediate suffixes
# (.fNNN, .part, .temp) and dedup numbering like " (1)".
MAX_FILENAME_BYTES = 255         # Per-component byte limit (NAME_MAX)
FILENAME_STEM_RESERVE_BYTES = 40 # Headroom kept free below NAME_MAX for the stem
COOKIES_FILE = Path("/data/cookies.txt")  # yt-dlp cookies file path
AUDIO_EXTENSIONS = ['.flac', '.opus', '.m4a', '.webm', '.mp3', '.ogg', '.aif', '.aiff']
# Incoming lossless formats normally pass through FLAC before conversion, or
# stop at FLAC with conversion off. An explicit AIFF target bypasses that
# intermediate, preserving an existing AIFF and converting the others directly.
# ".wvp" is WavPack
# in the ".wv.wvp" disguise vinyl rips on Usenet like to wear.
LOSSLESS_TO_FLAC_EXTENSIONS = ['.wav', '.aif', '.aiff', '.ape', '.wv', '.wvp']
INCOMING_AUDIO_EXTENSIONS = list(dict.fromkeys(AUDIO_EXTENSIONS + LOSSLESS_TO_FLAC_EXTENSIONS))
# What the library index reads. Wider than AUDIO_EXTENSIONS, which is what
# MusicGrabber itself writes: a library also holds what its owner put there by
# hand, and the audit, the player and the duplicate checks should all see it.
LIBRARY_AUDIO_EXTENSIONS = list(dict.fromkeys(
    AUDIO_EXTENSIONS + ['.wav', '.wave', '.wma', '.ape', '.wv', '.aac', '.mp4', '.oga']
))

# Directory names that library scans must never walk into. NAS and desktop
# operating systems love to drop a hidden bin inside the very share you asked
# them to look after, so a deleted album can sit in @Recycle for weeks looking
# for all the world like it is still in the library. Matched case-insensitively
# on the directory name alone, at any depth (bar the root-only names below).
#
# Also covers macOS/Windows metadata dumps, and the fseventsd/Spotlight caches
# that make a Time Machine volume take a fortnight to scan.
EXCLUDED_SCAN_DIR_NAMES = frozenset({
    '.trash',                # MusicGrabber's own bin, plus generic *nix
    '.trash-1000',           # Linux/Synology per-UID trash (see also prefix match below)
    '.trashes',              # macOS on removable/network volumes
    '@recycle',              # QNAP Network Recycle Bin
    '@recycle.bin',          # QNAP, older firmware
    '#recycle',              # Synology Recycle Bin
    '$recycle.bin',          # Windows/SMB shares
    'recycler',              # Windows, pre-Vista
    '.upgrade_quarantine',   # MusicGrabber's upgrade holding pen
    '.mg_staging',           # per-job download staging, see STAGING_DIR_NAME
    '@eadir',                # Synology thumbnail/index sidecar folders
    '.ds_store',             # macOS, a directory in some sync-tool wreckage
    '.spotlight-v100',       # macOS Spotlight index
    '.fseventsd',            # macOS filesystem event log
    '.documentrevisions-v100',
    '.temporaryitems',
    'system volume information',  # Windows/SMB
    'lost+found',            # fsck salvage, never music
})

# Per-UID Linux trash folders are `.Trash-1000`, `.Trash-1001`, and so on, so an
# exact-name set can never catch the lot. Prefix-matched, case-insensitively.
EXCLUDED_SCAN_DIR_PREFIXES = ('.trash-',)

# The plain, un-dotted names above are bins that NAS firmware puts at the top of
# a share, and only there. Anywhere deeper they are far more likely to be a
# band's album (ZZ Top's Recycler, say), so they are matched at the top level
# only. The dot-names, the staging folder and @eaDir (Synology drops one in every
# folder it indexes) are still matched at any depth.
EXCLUDED_SCAN_DIR_ROOT_ONLY = frozenset({
    '@recycle',
    '@recycle.bin',
    '#recycle',
    '$recycle.bin',
    'recycler',
    'system volume information',
    'lost+found',
})

# Each download gets its own directory under {music_dir}/.mg_staging/ to work in.
# yt-dlp writes its .part, .webp and final files there, and only the finished
# audio is moved into the library. Two jobs for the same track therefore cannot
# scribble on each other's working files, which they cheerfully used to do.
STAGING_DIR_NAME = '.mg_staging'

# YouTube 403 retry
YTDLP_403_MAX_RETRIES = 2       # Retry attempts on 403/Forbidden errors
YTDLP_403_RETRY_DELAY = 3       # Seconds between retries

# YouTube bot/backoff handling
BOT_BACKOFF_MIN_SECONDS = 5
BOT_BACKOFF_MAX_SECONDS = 20

# YouTube player client override (empty = yt-dlp default / web client)
YTDLP_PLAYER_CLIENT = os.getenv("YTDLP_PLAYER_CLIENT", "")

# Rate limiting
RATE_LIMIT_REQUESTS = 200        # Max requests per IP per window  -  single-user tool, be generous
RATE_LIMIT_WINDOW = 60           # Window size in seconds

# Login hardening
LOGIN_MAX_ATTEMPTS = int(os.getenv("LOGIN_MAX_ATTEMPTS", "5"))
LOGIN_LOCKOUT_SECONDS = int(os.getenv("LOGIN_LOCKOUT_SECONDS", "900"))
LOGIN_ATTEMPT_WINDOW = int(os.getenv("LOGIN_ATTEMPT_WINDOW", "900"))

# Download token auth (for browser file downloads without exposing session tokens in URLs)
DOWNLOAD_TOKEN_TTL_SECONDS = int(os.getenv("DOWNLOAD_TOKEN_TTL_SECONDS", "60"))

# Playback credentials live in an HttpOnly cookie, never in an audio URL.
# The UI renews it while playing so long tracks can still seek after five minutes.
STREAM_COOKIE_NAME = "musicgrabber_playback"
# The player's converted copies (library/player_transcode.py): how many to
# keep in the temp folder, and how long one conversion may take.
PLAYER_TRANSCODE_CACHE_FILES = 24
PLAYER_TRANSCODE_TIMEOUT_SECONDS = 300
# Maximum number of paths per Native player's saved-check request.
SAVED_CHECK_LIMIT = 5000
# Most tracks one "bin from the library" request may name (library/library_bin.py).
# An album is a dozen or two; this is a ceiling for the odd box set, not a target.
MANAGE_BIN_MAX_TRACKS = 200

# The lossless check (library/lossless_check.py): the FLAC Verifier by
# FraysKosher, AGPL-3.0-or-later, installed unmodified by the Dockerfile as the
# release's static Linux binary for the image's architecture. Moving the pin
# means the Dockerfile's version and both checksums together, and this version
# with them; every verdict recorded under another version is then checked
# again by the background pass.
LOSSLESS_CHECK_BINARY = "/opt/flac-verifier/flac-verifier-rs"
LOSSLESS_CHECK_ENGINE_VERSION = "flac-verifier 4.3.1"
# A file usually takes two or three seconds; a long live recording, longer.
LOSSLESS_CHECK_TIMEOUT_SECONDS = 300
# Files checked at once by the background library pass. Each is one CPU core
# for its few seconds, so a small NAS may want 1.
LOSSLESS_CHECK_WORKERS = int(os.getenv("LOSSLESS_CHECK_WORKERS", "2"))

# The sound analyser behind Songs like this one (library/sound_engine/): its own
# Python with numpy and tract only, built by the Dockerfile. The version moves
# with the engine's ENGINE_VERSION whenever what it measures or how the dials
# are worked out changes, and every analysis made under another version is then
# redone in the background. The weights (Essentia's, from UPF's Music
# Technology Group, CC BY-NC-SA 4.0) are fetched into SOUND_MODELS_DIR (beside
# DB_PATH, further down) by the worker on first use, never baked into the image.
SOUND_ANALYSER_PYTHON = "/opt/sound-analyser/bin/python"
SOUND_ENGINE = "/opt/musicgrabber/library/sound_engine/engine.py"
SOUND_ENGINE_VERSION = "1"
STREAM_TOKEN_TTL_SECONDS = max(5, min(300, int(os.getenv("STREAM_TOKEN_TTL_SECONDS", "300"))))
# How long an HLS preview's server-side address stays playable. The browser keeps
# a resolved preview for two minutes; SoundCloud's signed links last about two hours.
PREVIEW_STREAM_TTL_SECONDS = 600

# Transport security
HTTPS_ONLY = os.getenv("HTTPS_ONLY", "false").lower() == "true"
HSTS_MAX_AGE = int(os.getenv("HSTS_MAX_AGE", "31536000"))
# Reverse proxies whose X-Forwarded-For and X-Forwarded-Proto we believe: a comma
# separated list of IPs and/or CIDRs, e.g. "172.18.0.0/16,10.0.0.5". Parsed (and
# any malformed entry grumbled about and skipped) in core/middleware.py.
TRUSTED_PROXIES = os.getenv("TRUSTED_PROXIES", "") or "127.0.0.1,::1"
ALLOW_API_KEY_QUERY_PARAM = os.getenv("ALLOW_API_KEY_QUERY_PARAM", "false").lower() == "true"

# Configuration from environment - structural paths
MUSIC_DIR = Path(os.getenv("MUSIC_DIR", "/music"))
DB_PATH = Path(os.getenv("DB_PATH", "/data/music_grabber.db"))
SOUNDCLOUD_DEVICE_DEFAULT = DB_PATH.parent / "soundcloud" / "device.wvd"
# The sound analyser's weights (see SOUND_ANALYSER_PYTHON), fetched on first use.
SOUND_MODELS_DIR = DB_PATH.parent / "models" / "sound"
SOUNDCLOUD_DRM_PYTHON = Path("/opt/soundcloud-drm/bin/python")
SOUNDCLOUD_DEVICE_CHECK_TIMEOUT = 10
# A copy of the database is put aside beside it before a new version changes it,
# named for the version that wrote it. This many of the newest are kept.
DB_UPGRADE_BACKUPS_KEPT = 3
DB_NIGHTLY_BACKUPS_KEPT = 7
DB_NIGHTLY_BACKUP_HOUR_UTC = 3
DB_NIGHTLY_BACKUP_CHECK_INTERVAL = 15 * 60

# Persistent library index. A disposable, rebuildable cache of facts about every
# audio file under a library root, living in its own database file so that a
# housekeeping write can never share a lock domain with a download, and so that
# the recovery procedure for a corrupt index is "delete the file".
LIBRARY_INDEX_DB_PATH = Path(
    os.getenv("LIBRARY_INDEX_DB_PATH", str(DB_PATH.parent / "music_grabber_library_index.db"))
)
LIBRARY_INDEX_WRITE_BATCH = int(os.getenv("LIBRARY_INDEX_WRITE_BATCH", "500"))
LIBRARY_INDEX_BUSY_TIMEOUT_MS = int(os.getenv("LIBRARY_INDEX_BUSY_TIMEOUT_MS", "5000"))
# How often a root is reconciled against the disk. Once MusicGrabber's own file
# changes are hooked, this exists only to catch external organisers, and those
# run on human schedules rather than quarter-day ones.
LIBRARY_INDEX_RECONCILE_HOURS = int(os.getenv("LIBRARY_INDEX_RECONCILE_HOURS", "24"))
# Deliberately offset from the upgrade scan's 45 second settle, so the two never
# start together and race each other to the same mount.
LIBRARY_INDEX_START_DELAY = int(os.getenv("LIBRARY_INDEX_START_DELAY", "300"))
# The delete guard. A walk that quietly returned a fraction of the library (a
# half-mounted share, a permissions change on one subtree) must never be allowed
# to publish that as "the user deleted everything". Below this fraction of the
# previous count, deletions are refused, loudly, and the index is left exactly as
# it was for the next pass to sort out. A library that genuinely halved will be
# correct one day later and nobody will notice; an index that deleted itself is a
# duplicate-detection outage that lasts until somebody spots it.
LIBRARY_INDEX_DELETE_FLOOR = float(os.getenv("LIBRARY_INDEX_DELETE_FLOOR", "0.5"))
# A cold build of a real library is twenty minutes of total silence, which is
# indistinguishable from twenty minutes of being wedged. Say something every so
# often. A warm pass finishes long before the first line is due and stays quiet.
# Idea borrowed from Michael Strong's persistent-library-index branch.
LIBRARY_INDEX_PROGRESS_SECONDS = int(os.getenv("LIBRARY_INDEX_PROGRESS_SECONDS", "30"))
# How long a look at what is behind music_dir is believed (library/library_mount.py),
# and how often a download held at the door while the library is missing looks
# again. Reading /proc/self/mountinfo is cheap; this is about not asking it six
# times per track during a bulk import.
LIBRARY_MOUNT_RECHECK_SECONDS = 30
# The way out for a setup whose library honestly shows a different filesystem
# from one start to the next, which would otherwise trip the check every time.
# Only a plain "no" switches it off; a typo leaves the guard where it is.
LIBRARY_MOUNT_CHECK = os.getenv("LIBRARY_MOUNT_CHECK", "true").strip().lower() not in ("false", "0", "no", "off")

# Lyric search (library/lyrics_index.py, search/lyric_suggestions.py). The .lrc
# files beside the music are read into the library index database so a half-
# remembered line can find the song you already own. The refresh is deliberately
# polite, because a Raspberry Pi is somebody's whole media server: a short sleep
# every LYRICS_REFRESH_BATCH files, and no .lrc bigger than LYRICS_MAX_LRC_BYTES
# (a real one is a few kilobytes; a megabyte "lyric" file is something else).
LYRICS_REFRESH_BATCH = 300
LYRICS_REFRESH_PAUSE_SECONDS = 0.25
LYRICS_MAX_LRC_BYTES = 256 * 1024
LYRICS_STARTUP_DELAY_SECONDS = 90
# Fewer words than this and half the library matches, so lyric search waits for more.
LYRIC_MIN_WORDS = 3
# The suggestions ask this source (through the registry) which song a line comes
# from. How many results to read, how many songs to offer, and how long to wait.
LYRIC_SUGGEST_SOURCE = "youtube"
LYRIC_SUGGEST_FETCH = 8
LYRIC_SUGGEST_MAX = 5
LYRIC_SUGGEST_TIMEOUT_SECONDS = 45
ROOT_PATH = _normalise_root_path(os.getenv("ROOT_PATH", ""))

# Other settings that don't change at runtime (not in UI)
SLSKD_REQUIRE_FREE_SLOT = os.getenv("SLSKD_REQUIRE_FREE_SLOT", "true").lower() == "true"
SLSKD_MAX_RETRIES = int(os.getenv("SLSKD_MAX_RETRIES", "5"))
WATCHED_PLAYLIST_CHECK_HOURS = int(os.getenv("WATCHED_PLAYLIST_CHECK_HOURS", "24"))
WATCHED_HISTORY_RECHECK_HOURS = int(os.getenv("WATCHED_HISTORY_RECHECK_HOURS", "24"))
# How often the library health scan runs (hours): index refresh, upgrade
# candidates, the provenance report, and empty files. Cheap and network-free, so
# daily is plenty. The name predates the health scan, and renaming an env var
# breaks compose files quietly, so it stays.
UPGRADE_SCAN_INTERVAL_HOURS = int(os.getenv("UPGRADE_SCAN_INTERVAL_HOURS", "24"))
# The health scan moves empty (0 byte) audio files to Trash on its own, but only
# a few at a time. A mount having a funny turn can report every size as 0, and
# the cure for that is not binning the library. More than EMPTY_FILE_LIMIT empty
# files, or EMPTY_FILE_MAX_SHARE of the library or more, and it moves nothing and
# says so. A file must also have sat untouched for EMPTY_FILE_MIN_AGE_HOURS, so
# a download still being written is left to finish.
EMPTY_FILE_LIMIT = 10
EMPTY_FILE_MAX_SHARE = 0.01
EMPTY_FILE_MIN_AGE_HOURS = 24
# How many row writes the upgrade scan batches into one transaction. SQLite in
# WAL mode fsyncs on every commit, and committing once per file means one fsync
# per file; on a twenty thousand track library that is twenty thousand of them
# to record that nothing much happened. Batching trades a little lost work on a
# crash (which the next scan redoes anyway) for a great deal less syncing.
UPGRADE_SCAN_WRITE_BATCH = int(os.getenv("UPGRADE_SCAN_WRITE_BATCH", "500"))
# How long a per-candidate upgrade search result stays cached before a revisit
# re-searches (seconds). Keeps the Watched Upgrades page snappy without re-hammering
# sources on every visit. Default 4 hours.
UPGRADE_SEARCH_TTL_SECONDS = int(os.getenv("UPGRADE_SEARCH_TTL_SECONDS", str(4 * 3600)))
# Minimum match confidence (0..1) for a found result to count as the same track.
# Deliberately high: we are proposing to replace a file, not just rank a search.
UPGRADE_MATCH_FLOOR = float(os.getenv("UPGRADE_MATCH_FLOOR", "0.6"))
WATCHED_REFRESH_STALE_SECONDS = int(os.getenv("WATCHED_REFRESH_STALE_SECONDS", "1800"))
# How many consecutive "not found" (404) refreshes before we assume a watched
# playlist has genuinely vanished upstream and auto-pause it. We wait for a few
# strikes so a transient blip, a private playlist, or an expired login token
# doesn't get a playlist paused on the strength of one bad fetch.
WATCHED_GONE_STRIKES_BEFORE_PAUSE = int(os.getenv("WATCHED_GONE_STRIKES_BEFORE_PAUSE", "3"))

# AcoustID audio fingerprinting  -  because guessing metadata from titles
# is about as reliable as asking YouTube commenters for facts.
# API key is now configurable via Settings; this is just the confidence threshold.
ACOUSTID_MIN_SCORE = 0.8         # Below this, the match is too dodgy to trust
# Stricter matching bins a file only on a fingerprint at least this sure, and only
# when every recording at that strength disagrees with what was asked for.
ACOUSTID_STRICT_SCORE = 0.9
MIN_SONG_DURATION_SECS = 30      # Files shorter than this are too brief to fingerprint reliably
MAX_AUDIO_START_OFFSET_SECS = 1.0  # Start offsets above this indicate a preview segment, not a full track
# Every download is decoded to the end, because a header can say anything: a FLAC
# encoded to a pipe claims no samples at all, and one cut off halfway still claims
# the full song. Within this much, the header and the audio agree.
LENGTH_AGREEMENT_SECS = 2.0
LENGTH_AGREEMENT_RATIO = 0.02
TIMEOUT_LENGTH_DECODE = 300      # A two-hour mix decodes in about 15 seconds; this is for slow disks
# Strict artist matching (album, bulk and watched downloads). A candidate whose
# length disagrees with the requested recording by more than 8 s or 5% (the
# tighter of the two) is somebody else's version; a name has to score at least
# the threshold to count as the same act. See metadata/artist_match.py.
STRICT_DURATION_TOLERANCE_SECS = float(os.getenv("STRICT_DURATION_TOLERANCE_SECS", "8"))
STRICT_DURATION_TOLERANCE_FRAC = float(os.getenv("STRICT_DURATION_TOLERANCE_FRAC", "0.05"))
STRICT_ARTIST_MATCH_THRESHOLD = 0.8
MB_DURATION_TOLERANCE = 0.10     # 10% either side of MusicBrainz expected duration; outside = wrong track
# Manual picks may intentionally differ from MusicBrainz, but the downloaded
# bytes should still resemble the duration advertised by the exact result the
# user clicked. Only reject a substantial shortfall so rounding and metadata
# drift do not turn into false preview alarms.
SELECTED_RESULT_DURATION_TOLERANCE = 0.10
SELECTED_RESULT_MIN_SHORTFALL_SECS = 15.0
# A playlist states the exact length of the version that was saved, so it gets
# far tighter bands than a MusicBrainz guess. Each band is "within this many
# seconds or this fraction of the length, whichever is wider"; the floor soaks up
# Spotify's embed giving decimals where its page gives whole seconds, and a
# search result's "M:SS" rounding.
PLAYLIST_LENGTH_EXACT_SECS = 2.0       # search score +60
PLAYLIST_LENGTH_EXACT_RATIO = 0.015
PLAYLIST_LENGTH_CLOSE_SECS = 4.0       # search score +30
PLAYLIST_LENGTH_CLOSE_RATIO = 0.03
PLAYLIST_LENGTH_PLAUSIBLE_SECS = 15.0  # no score; beyond this a candidate sorts after the rest
PLAYLIST_LENGTH_PLAUSIBLE_RATIO = 0.08
PLAYLIST_LENGTH_WAY_OFF_RATIO = 0.25   # beyond this, -90 rather than -60
# The downloaded file against the playlist's length: fades, trimmed silence and
# encoder padding move a few seconds, a live version or another edit far more.
PLAYLIST_DURATION_TOLERANCE_SECS = 4.0
PLAYLIST_DURATION_TOLERANCE_RATIO = 0.03
SILENCE_DETECT_DURATION = 8.0    # Seconds of continuous silence that flags a sabotaged track
SILENCE_DETECT_NOISE = -50.0     # dB threshold below which audio counts as silence
SILENCE_DETECT_MIN_START = 15.0  # Ignore silence that starts before this point (legitimate intros)
SILENCE_DETECT_MAX_END_FRAC = 0.60  # Only scan the first 60% of the track, leaves hidden/secret tracks alone

# Incomplete albums (ingest/album_gaps.py)
ALBUM_GAP_MIN_TRACKS = 3         # Fewer than this in one folder is loose songs, not an album
ALBUM_GAP_RETRY_DAYS = 30        # Ask again this long after MusicBrainz had no tracklist
ALBUM_GAP_GIVE_UP_AFTER = 5      # Refusals in a row before a check stops; pressing it again resumes

# The MusicBrainz queue (metadata/mbclient.py). MusicBrainz allows each IP about
# one request a second on average and answers the rest with a 503. Every install
# shares one User-Agent, and an application that misbehaves can be throttled as a
# whole, so this is a promise kept on behalf of every MusicGrabber out there.
MB_REQUEST_INTERVAL = 1.0        # Seconds between requests, across the whole process
MB_BACKOFF_START = 2.0           # First pause for everyone after a 503 or 429
MB_BACKOFF_MAX = 16.0            # Doubling stops here; the next success clears it
MB_FULL_EXTRA_TRIES = 2          # More goes when its whole server is full, not just fed up with us
MB_PERSON_MAX_WAIT = 5.0         # A person waits this long for a turn, then hears it is busy
MB_CACHE_SECS = 600              # A search, its download, and its tagging ask the same things
MB_CACHE_ENTRIES = 256           # Answers kept, oldest out first
MB_CACHE_MAX_BYTES = 1_000_000   # A bigger answer (a 100-release browse) is not kept

# Watched artists  -  MusicBrainz artist search and singles polling
MB_ARTIST_SEARCH_LIMIT = 5       # Candidate results returned when searching by name
TIMEOUT_MUSICBRAINZ_ARTIST = 10  # Artist search + singles listing HTTP timeout

# Recording lookup  -  choosing which album a downloaded track belongs to.
#
# MusicBrainz scores text matches purely on string similarity, so every recording
# of a popular song ties on 100 and the ordering between them is arbitrary. It is
# also not stable: the same query run twice returns different slices, which for
# Radiohead managed 0% overlap across three attempts. Asking for one result and
# hoping it is the studio album is therefore a raffle, and we kept losing.
#
# So we ask for a proper shortlist, ask a second time with a studio-album filter,
# and pick the recording before picking the release. Tuned against the corpus in
# tests/fixtures/mb_corpus.json; see tests/tools/eval_mb_strategies.py.
MB_RECORDING_SEARCH_LIMIT = 25   # Shortlist size per query; 100 measured no better
MB_TEXT_SCORE_FLOOR = 85         # Below this the text match is too shaky to trust
MB_RECORDING_SPREAD_WEIGHT = 3.0  # Weight on log1p(release count) when ranking recordings
MB_ALT_TAKE_PENALTY = 12.0       # Penalty for live/remix/demo markers in a recording title
# A recording seen on only a handful of releases is weak evidence for popular
# songs: live bootlegs often occupy the whole search page one recording at a
# time. In that narrow case, resolve the exact-title release group instead.
MB_RELEASE_GROUP_FALLBACK_MAX_RELEASES = 4
# Penalty when the recording title is what we asked for plus extra qualifiers,
# e.g. "(Boombox Rehearsals)" or "(Masters at Work RAW dub)". Deliberately heavy:
# when every candidate is a variant the penalty cancels out, so it can only help.
MB_TITLE_MISMATCH_PENALTY = 25.0

# Lucene fragment restricting a recording search to official studio albums. Used
# as a second opinion, never on its own: it is lethal to tracks whose only home is
# a single or an EP, which is most of dance music.
MB_STUDIO_ALBUM_FILTER = (
    " AND primarytype:album AND status:official"
    " AND NOT secondarytype:live AND NOT secondarytype:compilation"
)

# ListenBrainz API  -  used for similar artist exploration and "Created for You" playlists
# (public API, no auth required for either)
LISTENBRAINZ_API_URL = "https://api.listenbrainz.org"
TIMEOUT_LISTENBRAINZ = 10
TIMEOUT_LISTENBRAINZ_PLAYLIST = 15   # Per-playlist JSPF fetch

# External scrobbling (library/scrobbles.py): Native's counted plays, passed on
# to ListenBrainz (above, or an account's own compatible server) and Last.fm.
LASTFM_API_URL = "https://ws.audioscrobbler.com/2.0/"
LASTFM_AUTH_URL = "https://www.last.fm/api/auth/"
TIMEOUT_SCROBBLE = 15
SCROBBLE_BATCH_SIZE = 50             # Last.fm's ceiling per call; ListenBrainz takes more
SCROBBLE_TICK_SECONDS = 60           # How often the outbox looks for retries that are due
# Waits after each failed send, the last repeating until the listen is too old to bother.
SCROBBLE_RETRY_SECONDS = (60, 300, 1800, 7200, 21600)
SCROBBLE_MAX_AGE_DAYS = 14           # Last.fm ignores older scrobbles, so both give up here

# Discovery: Native's own play history as a taste signal (library/discovery.py).
# It only leads once there is enough of it to be a taste rather than a test play:
# a handful of plays must not outvote a media server's years of counts.
NATIVE_SEED_DAYS = 30           # how far back "what you play" looks
NATIVE_SEED_MIN_PLAYS = 20      # plays in that window before Native seeds anything

# "Made for you": the weekly track list (library/made_for_you.py).
WEEKLY_PICKS_SIZE = 25          # tracks in a week's list
WEEKLY_PICKS_MISSING = 8        # of those, tracks missing from artists the account already plays
WEEKLY_PICKS_SEEDS = 14         # taste seeds drawn to build a list from
WEEKLY_PICKS_MISSING_SEEDS = 10 # most seeds whose own catalogue is checked for gaps
WEEKLY_PICKS_SIMILAR = 6        # similar artists asked for per seed
WEEKLY_PICKS_PER_ARTIST = 2     # most missing tracks taken from one artist
WEEKLY_PICKS_TOP_DEPTH = 25     # how far down an artist's top songs to look for a gap
WEEKLY_PICKS_WORKERS = 5        # parallel Apple lookups, as many as the UI uses
WEEKLY_PICKS_REMEMBER_DAYS = 56 # eight weeks of "already offered", so lists do not repeat

# Cover art fallback chain  -  we try really hard to get proper album art
COVER_ART_TIMEOUT = 10           # Per-source HTTP timeout for cover art fetches
ITUNES_SEARCH_URL = "https://itunes.apple.com/search"

# Default settings for fields that need startup values
# Enables conversion to AUDIO_FORMAT; it has never meant "always FLAC", which is
# precisely why the old DEFAULT_CONVERT_TO_FLAC spelling had to go. That spelling
# is still honoured so existing deployments carry on unchanged.
DEFAULT_CONVERT_AUDIO = os.getenv(
    "DEFAULT_CONVERT_AUDIO",
    os.getenv("DEFAULT_CONVERT_TO_FLAC", "false"),
).lower() == "true"

# The official tracks API, now at apiv2 (tracks.monochrome.st answers audio
# requests with a redirect there). This is a fixed protocol; retired
# frontend/API environment overrides remain ignored.
MONOCHROME_TRACKS_API_URL = "https://apiv2.monochrome.st"
# Since 2026-12 audio needs a playback session: a Turnstile token from the
# challenge page, swapped at /session for twelve hours of "?s=" on every audio
# request to Monochrome's own hosts. Search still needs nothing.
MONOCHROME_SITE_URL = "https://monochrome.st"
MONOCHROME_CHALLENGE_URL = MONOCHROME_SITE_URL + "/challenge"
MONOCHROME_VERIFY_TRACK_URL = MONOCHROME_SITE_URL + "/track/x:jJX-34yA7aUZSQy44C_diOL9yLutHK_ot3IxEwT0m9g"
MONOCHROME_SESSION_URL = MONOCHROME_TRACKS_API_URL + "/session"
MONOCHROME_SESSION_HOSTS = frozenset({
    "apiv2.monochrome.st", "tracks.monochrome.st", "search-api.monochrome.st", "senl.monochrome.st",
})
MONOCHROME_SESSION_RENEW_SKEW = 30 * 60  # Renew this close to expiry, as monochrome.st itself does
MONOCHROME_AUTH_BACKOFF = 15 * 60  # After a failed automatic check, wait this long before another browser
TIMEOUT_MONOCHROME_AUTH = 90  # The whole challenge browser, start to token
MONOCHROME_RELAY_API_URL = "https://indiachrome.pages.dev"
MONOCHROME_STREAM_CACHE_TTL = 5 * 60
MONOCHROME_STREAM_CACHE_SIZE = 256
# The Settings "Test Monochrome" diagnostic downloads this for real, then throws
# it away. Radiohead's Creep is also the health-check probe track: old, everywhere,
# and staying everywhere. Keep it to something no catalogue is likely to lose.
MONOCHROME_TEST_QUERY = os.getenv("MONOCHROME_TEST_QUERY", "Radiohead - Creep")

# Apple Music's public catalogue (toolkit/apple_catalogue.py): a lookup, never a source.
APPLE_CATALOGUE_STOREFRONT = "gb"
TIMEOUT_APPLE_CATALOGUE = 10

# Deezer public API, until it closes in January 2027: playlist import, and naming
# Indiachrome's /album/d:ID links. Every call goes through toolkit/deezer.py.
DEEZER_API_URL = os.getenv("DEEZER_API_URL", "https://api.deezer.com")
TIMEOUT_DEEZER = int(os.getenv("TIMEOUT_DEEZER", "10"))

# Album details when MusicBrainz has none: it is slow to ingest new releases, so
# fresh singles come back album-less and never leave Singles/. Apple's catalogue
# is asked instead, and trusted only when it is confidently the same track. Deezer
# did this first; the names stay, since people have them in their compose files.
DEEZER_METADATA_MATCH_FLOOR = float(os.getenv("DEEZER_METADATA_MATCH_FLOOR", "0.65"))
DEEZER_METADATA_SEARCH_LIMIT = int(os.getenv("DEEZER_METADATA_SEARCH_LIMIT", "5"))

# Source health checks: living the pirate lifestyle means free services come and
# go, so we check whether each source can actually deliver before showing its
# results. A failed check parks the source for a cooldown, then we re-check.
SOURCE_HEALTH_CHECK_INTERVAL = int(os.getenv("SOURCE_HEALTH_CHECK_INTERVAL", "600"))  # re-check a source's health at most this often (seconds)
SOURCE_HEALTH_COOLDOWN = int(os.getenv("SOURCE_HEALTH_COOLDOWN", "600"))              # how long a failed source stays auto-disabled (seconds)
SERVICECHECK_TIMEOUT = int(os.getenv("SERVICECHECK_TIMEOUT", "8"))                    # per-source health probe timeout (seconds)

# Library scans: serve cached listings and bound duplicate lookup waits.
LIBRARY_SCAN_TTL_SECONDS = 300
LIBRARY_SCAN_RETRY_SECONDS = 30

# Update check: asks GitLab's public tags API for the newest vX.Y.Z release so the
# UI can say so before a download trips over a source that moved house last week.
UPDATE_CHECK_TAGS_URL = "https://gitlab.com/api/v4/projects/g33kphr33k%2Fmusicgrabber/repository/tags"
UPDATE_CHECK_CHANGELOG_URL = "https://gitlab.com/g33kphr33k/musicgrabber/-/blob/main/CHANGELOG.md"
UPDATE_CHECK_INTERVAL = 12 * 3600   # how long a successful answer is trusted (seconds)
UPDATE_CHECK_RETRY = 3600           # how long to sulk after GitLab fails to answer (seconds)
TIMEOUT_UPDATE_CHECK = 5
