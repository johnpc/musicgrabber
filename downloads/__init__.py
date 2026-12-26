"""Downloading a track, start to finish.

One module per worker (worker_ytdlp, worker_direct, worker_slskd, worker_playlist), each
owning only how it acquires the bytes and what it tries when they are wrong. Everything
after the bytes land is shared: finish.py, and the steps it calls (audio, checks, naming,
staging, m3u, media_servers, watched). jobs.py is the job row underneath them all."""
