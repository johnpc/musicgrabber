# vendor/wheels

Prebuilt wheels that PyPI does not provide. Currently one resident.

## tract-0.23.10-cp315-cp315-linux_aarch64.whl

The Python bindings for [sonos/tract](https://github.com/sonos/tract), a Rust ONNX inference
engine. PyPI ships a cp315 wheel for `tract` on x86_64 (and macOS, Windows, and musl), but
none for Linux aarch64. The Docker image is built for `linux/amd64` and `linux/arm64`, so the
arm64 half needs this one. amd64 should keep using the PyPI wheel.

| | |
|---|---|
| Package | `tract` 0.23.10 (the latest on PyPI at the time of building) |
| Licence | Apache-2.0 OR MIT |
| Provenance | Built from the PyPI sdist (`tract-0.23.10.tar.gz`), not downloaded. No official aarch64 wheel exists on PyPI, and the sonos/tract GitHub releases carry only CLI tarballs, no wheels. |
| Built | 2026-11-27, under QEMU on x86_64, about 43 minutes (2,563 s) |
| Tag | `linux_aarch64`, deliberately not relabelled `manylinux`; it was built against Debian 13 (glibc 2.41) and claiming an older glibc would be a fib. It installs fine with pip on `python:3.15-slim` (Debian, glibc). It will not work on Alpine/musl. |
| Size | 10,183,432 bytes |
| sha256 | `9c8d977a03b5baf2778fa5ce88fbad19578b849d095e56d8a9c400f21614bb71` |

For comparison, the PyPI x86_64 wheel for the same version:

| | |
|---|---|
| File | `tract-0.23.10-cp315-cp315-manylinux_2_28_x86_64.whl` |
| sha256 | `772c74537d143e70c225734f9d856990e35a48ca940ece981e0d6f1db8fcbae5` |

### How it was built

From the repository root, using the `multiarch` buildx builder:

```
docker buildx build --builder multiarch --platform linux/arm64 \
  --build-arg TRACT_VERSION=0.23.10 \
  -f vendor/wheels/build-tract-arm64.Dockerfile \
  --output type=local,dest=vendor/wheels/out vendor/wheels
mv vendor/wheels/out/*.whl vendor/wheels/ && rmdir vendor/wheels/out
```

`build-tract-arm64.Dockerfile` starts from `python:3.15-slim`, installs gcc and rustup (minimal
profile) in a throwaway stage, runs `pip wheel tract==<version> --no-deps`, and exports only
the `.whl`. Neither the compiler nor Rust ends up in any shipped image.

### Verified

In an arm64 `python:3.15-slim` container (QEMU): `pip install numpy==2.5.5 <this wheel>`
succeeded (numpy 2.5.5 has native cp315 manylinux aarch64 wheels), `import tract` worked, and
the Essentia `mood_happy-discogs-effnet-1.onnx` model loaded and ran on a random `(1, 1280)`
float32 input, returning a `(1, 2)` float32 output of `[1.37e-04, 0.99986]`.

### When to rebuild

Only when the `tract` pin is bumped. Change `TRACT_VERSION`, rerun the command above, replace
the wheel, and update the version, size, and sha256 here. Check first whether PyPI has grown a
cp315 aarch64 wheel; if it has, delete this directory and enjoy never compiling Rust again.
