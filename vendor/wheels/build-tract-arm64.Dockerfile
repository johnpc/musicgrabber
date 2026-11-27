# Builds the tract (sonos) Python wheel for Python 3.15 on linux/arm64, because
# PyPI ships a cp315 wheel for x86_64 only. Throwaway: rustup and gcc live and
# die in the builder stage; only the .whl lands in the output stage.
#
# Rebuild ONLY when the tract pin moves (run from the repository root):
#
#   docker buildx build --builder multiarch --platform linux/arm64 \
#     --build-arg TRACT_VERSION=0.23.10 \
#     -f vendor/wheels/build-tract-arm64.Dockerfile \
#     --output type=local,dest=vendor/wheels/out vendor/wheels
#   mv vendor/wheels/out/*.whl vendor/wheels/ && rmdir vendor/wheels/out
#
# Under QEMU this is slow (rustc pretending to be an ARM chip); go and make tea.
FROM python:3.15-slim AS build
ARG TRACT_VERSION=0.23.10
ENV DEBIAN_FRONTEND=noninteractive \
    PATH=/root/.cargo/bin:$PATH
RUN apt-get update && \
    apt-get install -y --no-install-recommends gcc libc6-dev curl ca-certificates && \
    rm -rf /var/lib/apt/lists/*
RUN curl -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain stable
RUN pip install --no-cache-dir --upgrade pip setuptools wheel && \
    pip wheel "tract==${TRACT_VERSION}" --no-deps -w /out

FROM scratch
COPY --from=build /out/ /
