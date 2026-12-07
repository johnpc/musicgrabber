# Compile Bento4 for the target architecture; device files never enter this build.
# Pinned past the last tagged release (1.6.0-641, 2023) for the parser fixes since,
# several of them heap overflows found by fuzzing, in a tool that reads downloads.
FROM python:3.15-slim AS bento4-build
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl cmake g++ make && rm -rf /var/lib/apt/lists/*
RUN curl -fSL https://codeload.github.com/axiomatic-systems/Bento4/tar.gz/2e9fd276c20b37a403ce0752d9f4205dc5bc588f -o /tmp/bento4.tar.gz && \
    echo "2b5066e8ebd108744ebf9ce8fb8416f24e4be1d27d702257822ed78261d0e6f9  /tmp/bento4.tar.gz" | sha256sum -c - && \
    mkdir /tmp/bento4 && tar -xzf /tmp/bento4.tar.gz -C /tmp/bento4 --strip-components=1 && \
    cmake -S /tmp/bento4 -B /tmp/bento4-build -DCMAKE_BUILD_TYPE=Release && \
    cmake --build /tmp/bento4-build --target mp4decrypt --parallel 2 && \
    strip /tmp/bento4-build/mp4decrypt

FROM python:3.15-slim

# Install system dependencies
# gosu drops privileges after the entrypoint prepares /data ownership
# The upgrade brings the base image up to Debian's current security fixes; the
# python:3.15-slim tag is only rebuilt now and then, and a security scan of the
# stock image finds whatever Debian has fixed since.
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    ffmpeg \
    curl \
    gosu \
    libchromaprint-tools \
    tini \
    && rm -rf /var/lib/apt/lists/*

# Install yt-dlp (latest version); pick the right binary for the host arch
RUN ARCH=$(dpkg --print-architecture) && \
    if [ "$ARCH" = "arm64" ]; then \
        YT_DLP_BIN="yt-dlp_linux_aarch64"; \
    else \
        YT_DLP_BIN="yt-dlp"; \
    fi && \
    curl -L "https://github.com/yt-dlp/yt-dlp/releases/latest/download/${YT_DLP_BIN}" \
        -o /usr/local/bin/yt-dlp && \
    chmod a+rx /usr/local/bin/yt-dlp

# yt-dlp needs a JavaScript runtime to solve YouTube's player challenges. Without
# one it still works, sort of, but YouTube hands back a reduced format list and
# perfectly available tracks fail with "requested format is not available".
# yt-dlp enables deno and only deno by default, so deno it is; having it on PATH
# is the entire configuration. The official bin image is a single static binary
# built for both our architectures, which beats unzipping release archives per
# arch. 92MB on a 2.2GB image, and yt-dlp has deprecated going without.
COPY --from=denoland/deno:bin-2.9.8 /deno /usr/local/bin/deno

# Install Python dependencies
# pip first: the image's own pip, setuptools and wheel carry vendored copies of
# urllib3, msgpack and certifi that scanners read as ours, and only a newer pip
# replaces them. certifi has a floor because a CA bundle that still trusts
# revoked roots is the one thing here worth refusing to cache.
# bcrypt stays on 4.x on purpose: 5.x refuses passwords over 72 bytes, which
# would lock out anyone who set a long one.
RUN pip install --no-cache-dir --upgrade pip setuptools wheel && \
    pip install --no-cache-dir \
    fastapi~=0.165.0 \
    uvicorn[standard]~=0.54.0 \
    httpx~=0.29.0 \
    pydantic~=2.14.4 \
    mutagen~=1.48.1 \
    ytmusicapi==1.12.4 \
    playwright~=1.65.2 \
    "apprise>=2.3,<3" \
    bcrypt~=4.3.0 \
    pycryptodome~=4.6.0 \
    "PyJWT[crypto]~=2.15.1" \
    "certifi>=2026.11.20"

# SeleniumBase is kept beside Playwright rather than replacing the working
# Spotify/Amazon playlist scrapers. Its undetected mode is what gets an Amazon
# Music album page to name itself (amazonalbum.py); Playwright cannot.
# It floats within 4.x on purpose: Chrome below is whatever is current at build
# time, and SeleniumBase is where the fixes for Chrome's changes arrive. A pin
# only froze the half that does not break. test_amazon_album_names_itself (slow)
# is the safety net; <5 keeps out a major rewrite.
RUN pip install --no-cache-dir "seleniumbase>=4.59,<5"

# Install Playwright browsers into a fixed path so unprivileged users can find them.
# Without this, Playwright falls back to ~/.cache/ms-playwright which resolves differently per user.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN playwright install chromium --with-deps

# Playwright installs Xvfb, but SeleniumBase's virtual display also needs xauth.
# Its PyAutoGUI interaction helper loads the official Python image's _tkinter
# extension, whose Tcl/Tk runtime libraries are deliberately absent in slim.
RUN apt-get update && apt-get install -y --no-install-recommends xauth tk8.6 && \
    rm -rf /var/lib/apt/lists/*

# UC/CDP mode requires headed Google Chrome under Xvfb; true headless mode is
# intentionally detectable. Debian Chromium is the ARM fallback, where Google
# does not publish a Linux stable .deb.
RUN ARCH=$(dpkg --print-architecture) && \
    if [ "$ARCH" = "amd64" ]; then \
        curl -L https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb \
            -o /tmp/google-chrome.deb && \
        apt-get update && apt-get install -y --no-install-recommends /tmp/google-chrome.deb && \
        rm -f /tmp/google-chrome.deb; \
    else \
        apt-get update && apt-get install -y --no-install-recommends chromium chromium-driver; \
    fi && \
    rm -rf /var/lib/apt/lists/*

# Avoid runtime driver downloads. Google publishes the UC driver used by
# SeleniumBase for amd64; on ARM, seed its driver slot from Debian's matching
# Chromium package instead of downloading an unusable linux64 binary.
RUN ARCH=$(dpkg --print-architecture) && \
    if [ "$ARCH" = "amd64" ]; then \
        sbase get uc_driver stable; \
    else \
        SITE="$(python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')" && \
        cp /usr/bin/chromedriver "$SITE/seleniumbase/drivers/uc_driver" && \
        chmod 755 "$SITE/seleniumbase/drivers/uc_driver"; \
    fi

# Undetected mode patches its bundled driver on first use. Do that while building
# so the unprivileged server can launch it without write access to installed code.
RUN python -c "from pathlib import Path; import seleniumbase; from seleniumbase.undetected.patcher import Patcher; driver = Path(seleniumbase.__file__).parent / 'drivers' / 'uc_driver'; Patcher(executable_path=str(driver)).auto(); driver.chmod(0o755)"

# Tidal's signed-out web player uses regular SeleniumBase. Ship its matching
# driver as well, so opening a search never needs to install one at runtime.
RUN SITE="$(python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')" && \
    if [ "$(dpkg --print-architecture)" = "amd64" ]; then \
        CHROME_VERSION="$(google-chrome --product-version)" && \
        sbase get chromedriver "${CHROME_VERSION%%.*}"; \
    else \
        cp /usr/bin/chromedriver "$SITE/seleniumbase/drivers/chromedriver"; \
    fi && test -x "$SITE/seleniumbase/drivers/chromedriver"

# Selenium ships Selenium Manager, a Rust binary that downloads drivers. Nothing
# here asks it to: the driver is seeded above, and a build that needed it would
# fail loudly rather than fetch one. Its bundled zip crate carries fixable HIGH and
# CRITICAL CVEs that no Selenium release has picked up yet, so it does not ship.
RUN find "$(python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')/selenium/webdriver/common" \
        -name 'selenium-manager*' -delete

# Keep the optional SoundCloud plugin in its own Python runtime. It never
# loads into the ordinary yt-dlp process used by YouTube and other providers.
COPY --from=bento4-build /tmp/bento4-build/mp4decrypt /usr/local/bin/mp4decrypt
RUN python3 -m venv /opt/soundcloud-drm && \
    /opt/soundcloud-drm/bin/pip install --no-cache-dir --upgrade pip setuptools wheel && \
    curl -fSL https://codeload.github.com/arabikCC/yt-dlp-soundcloud-drm/tar.gz/7441f905b3b39d3314b3fc7d49cb29fd34e74095 -o /tmp/soundcloud-plugin.tar.gz && \
    echo "9ac2bdf4a586f2729eaee159f3273c21ab444c92a5632a1e4097e7f87155a2cf  /tmp/soundcloud-plugin.tar.gz" | sha256sum -c - && \
    /opt/soundcloud-drm/bin/pip install --no-cache-dir \
      'yt-dlp==2026.11.23' 'pywidevine==1.9.0' 'curl-cffi==0.17.0' /tmp/soundcloud-plugin.tar.gz && \
    /opt/soundcloud-drm/bin/pip uninstall -y pip && \
    rm /tmp/soundcloud-plugin.tar.gz

# The lossless check: the FLAC Verifier by FraysKosher, which reads a FLAC's
# audio to say whether it was ever lossy. Pinned at v4.1.4 (Engine 17.6), the
# release's static musl binary for this architecture, about 2 MB with no
# runtime of its own to drag in. AGPL-3.0-or-later; it runs unmodified, as a
# separate program, with its LICENSE beside it, and its source is the tagged
# commit 249ab58003819d765359298e67dcfacf2074a568. Upstream ships amd64 and
# arm64; anything else builds without it and the check reports itself not
# installed. Moving the pin means the version and both checksums here,
# LOSSLESS_CHECK_ENGINE_VERSION in core/constants.py to match, the source
# commit in guide/audio-quality-and-metadata.md, and a look at the licence in
# case it has moved. Verdicts from the old engine are checked again in the
# background, once, unless lossless_check._STILL_CURRENT says the new one only
# changes its mind about flagged files.
ARG TARGETARCH
RUN ARCH="${TARGETARCH:-$(dpkg --print-architecture)}" && \
    case "$ARCH" in \
      amd64) TRIPLE=x86_64-unknown-linux-musl; SUM=74b5fca10d307eab8b8583319c02b78c52c24ce16be0fc6407d11b62e5341c1f ;; \
      arm64) TRIPLE=aarch64-unknown-linux-musl; SUM=8eac35fdfaf0f0c6d7c1084785871ca94594411db0e088f050e80c4f7f6469f7 ;; \
      *) echo "FLAC Verifier: no build for $ARCH, the lossless check will be unavailable"; exit 0 ;; \
    esac && \
    curl -fSL "https://github.com/FraysKosher/flac-verifier/releases/download/v4.1.4/flac-verifier-cli-4.1.4-${TRIPLE}.tar.gz" \
      -o /tmp/flac-verifier.tar.gz && \
    echo "${SUM}  /tmp/flac-verifier.tar.gz" | sha256sum -c - && \
    mkdir -p /opt/flac-verifier && \
    tar -xzf /tmp/flac-verifier.tar.gz -C /opt/flac-verifier --no-same-owner flac-verifier-rs LICENSE && \
    chmod 0755 /opt/flac-verifier/flac-verifier-rs && \
    /opt/flac-verifier/flac-verifier-rs --version && \
    rm /tmp/flac-verifier.tar.gz

# The sound analyser behind Songs like this one (library/sound_engine/), in its
# own runtime with numpy and tract and nothing else, so librosa, numba, and
# their 500 MB never go near a Pi. tract (Sonos, Apache-2.0 or MIT) runs
# Discogs-EffNet and its heads from Essentia, by the Music Technology Group at
# Universitat Pompeu Fabra. Those weights are CC BY-NC-SA 4.0, so they are not
# in the image: the worker fetches them into /data/models/sound on first use,
# checked against library/sound_engine/models.json. PyPI has tract for amd64
# only. arm64 installs the wheel vendored in vendor/wheels/ if there is one and
# otherwise goes without, which leaves the engine in basic mode: tempo,
# loudness and friends, but no fingerprint or moods. entrypoint.sh rides along
# in the COPY only so it has something to copy when vendor/ does not exist;
# BuildKit forgives a glob that finds nothing as long as another source does.
# The vendored wheel is checked against vendor/wheels/SHA256SUMS. Moving a pin
# means new hashes here and there.
COPY entrypoint.sh vendor*/wheels/*.whl vendor*/wheels/SHA256SUMS /tmp/sound-wheels/
RUN ARCH="${TARGETARCH:-$(dpkg --print-architecture)}" && \
    python3 -m venv /opt/sound-analyser && \
    echo 'numpy==2.5.5 --hash=sha256:9c3e1ac3cd5d3329f4d38709ff4c21f0621bbe8779c094d6de8ec8347246fcdc --hash=sha256:a207eb88a18e30add597c366c1db7e79f48fc94084b8e7dbd0eefb95a645db12' \
      > /tmp/sound-analyser.txt && \
    if [ "$ARCH" = "amd64" ]; then \
      echo 'tract==0.23.10 --hash=sha256:772c74537d143e70c225734f9d856990e35a48ca940ece981e0d6f1db8fcbae5' \
        >> /tmp/sound-analyser.txt; \
    fi && \
    /opt/sound-analyser/bin/pip install --no-cache-dir --only-binary=:all: --require-hashes \
      -r /tmp/sound-analyser.txt && \
    if [ "$ARCH" != "amd64" ] && [ -f /tmp/sound-wheels/SHA256SUMS ]; then \
      (cd /tmp/sound-wheels && sha256sum -c SHA256SUMS) && \
      for whl in /tmp/sound-wheels/*.whl; do \
        /opt/sound-analyser/bin/pip install --no-cache-dir --no-deps "$whl"; \
      done; \
    fi && \
    /opt/sound-analyser/bin/pip uninstall -y pip && \
    rm -rf /tmp/sound-wheels /tmp/sound-analyser.txt

# Nothing past this point installs anything, and the server runs unprivileged
# with no write access to site-packages, so pip could not install at runtime
# either. What it can do is carry its own vendored urllib3, msgpack and
# setuptools, which scanners count as ours and which no amount of upgrading the
# rest of the image will touch. Without pip they have nowhere to be.
RUN pip uninstall -y pip

# The code lives in /opt/musicgrabber, not /app. /app/downloads has been one of
# the places we look for slskd's finished files since Soulseek support arrived,
# so people mount their downloads there; once the downloads package existed,
# that mount quietly replaced it and the app died on import. /app stays as the
# runtime user's home directory and is otherwise left to whatever you mount.
RUN mkdir -p /app
WORKDIR /opt/musicgrabber

# Copy application files
# One COPY per package: COPY of a directory copies its contents, so naming
# several on one line would tip them all into one directory in a heap.
COPY *.py /opt/musicgrabber/
COPY core /opt/musicgrabber/core/
COPY toolkit /opt/musicgrabber/toolkit/
COPY sources /opt/musicgrabber/sources/
COPY search /opt/musicgrabber/search/
COPY platforms /opt/musicgrabber/platforms/
COPY library /opt/musicgrabber/library/
COPY ingest /opt/musicgrabber/ingest/
COPY metadata /opt/musicgrabber/metadata/
COPY downloads /opt/musicgrabber/downloads/
COPY routes /opt/musicgrabber/routes/
COPY static /opt/musicgrabber/static/
COPY entrypoint.sh /opt/musicgrabber/

# Create the state directory and an empty writable library fallback. A real
# /music mount keeps its own host permissions; this affects only the image.
RUN mkdir -p /data /music && chmod 777 /music

# Make entrypoint executable
RUN chmod +x /opt/musicgrabber/entrypoint.sh

# Expose port (default; override with LISTEN_PORT env var)
EXPOSE 8080

# Health check - uses LISTEN_PORT if set, falls back to 8080. Asks wherever the app
# listens: an app bound to one LAN address does not answer on localhost, and the
# container would otherwise be declared unhealthy for ever while working perfectly.
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD addr="${LISTEN_ADDR:-0.0.0.0}"; \
        case "$addr" in 0.0.0.0|::|'[::]') host=localhost ;; *:*) host="[$addr]" ;; *) host="$addr" ;; esac; \
        curl -f "http://$host:${LISTEN_PORT:-8080}/" || exit 1

# Write print() output as it happens. Without this stdout is a pipe, Python
# block-buffers it, and app output turns up in docker logs late, out of order
# with uvicorn's (which goes to stderr), or not at all until something else
# happens to flush. Down here rather than at the top so it does not rebuild
# every layer above it.
ENV PYTHONUNBUFFERED=1

# Reap short-lived browser children as well as forwarding shutdown signals.
ENTRYPOINT ["/usr/bin/tini", "--"]

# Run the application
CMD ["/opt/musicgrabber/entrypoint.sh"]
