# NInfer-all (github.com/iamwavecut/ninfer-all, Apache-2.0): the first-party image `ordo/ninfer-all`,
# built by `ordo build ninfer-all`. A community fork of NInfer that adds model families upstream NInfer
# (services/ninfer) does not serve, among them Mistral 5 (NemoChonk). It reads its own artifact
# format (`ninferall-v4`), so the two engines are separate images and a separate catalog backend
# (`backend: ninfer-all`). Its ninfer-serve names several options differently from upstream's
# (--default-max-tokens, --default-thinking-budget, --pending-timeout-ms), so it has its own launcher,
# scripts/llamacpp/run-ninfer-all-serve.sh.
#
# Upstream's own Dockerfile at the pinned commit, with these deliberate changes:
#   1. The source is fetched by full commit sha inside the build, not COPYed from a local checkout.
#   2. Base images are pinned by index digest, not upstream's ARG-selected tags.
#   3. One architecture, sm_120a (the RTX 5090), not upstream's five-architecture default.
#   4. The runtime's CUDA library packages are installed at the exact versions the build linked,
#      not whatever NVIDIA's apt repository serves on the day of the build. Libraries the pinned
#      Ubuntu base already ships (libc6, libstdc++6, zlib1g) are left at the base's versions.
#   5. The binaries are linked into /usr/local/bin, where run-ninfer-all-serve.sh executes them, and the
#      image has no entrypoint: the compose command is the launcher.
#
# CUDA: the fork refuses to build sm_120a below CUDA 13.1 (CUDA 12.8/12.9 miscompile its kernels;
# CMakeLists.txt). The host driver stays on the 581.x branch (CUDA 13.0), so this image relies on
# CUDA minor-version compatibility, as upstream's image does: the binary carries sm_120a SASS (no PTX
# JIT at load), its libraries come from the 13.4 toolkit, and the runtime stage is plain Ubuntu, not a
# CUDA base image, so no `cuda>=13.4` requirement stops the container. That is the opposite of
# services/ninfer, whose CUDA base image does refuse a newer toolkit on this driver.

# nvidia/cuda:13.4.3-devel-ubuntu26.04 (upstream's default toolchain)
FROM nvidia/cuda:13.4.3-devel-ubuntu26.04@sha256:751ce45fa6934b382600b011a040a11d0ae0deb58040b43368098d859f6e156b AS build

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install --yes --no-install-recommends \
        ca-certificates \
        cmake \
        curl \
        file \
        git \
        libzstd-dev \
        make \
        meson \
        nasm \
        ninja-build \
        pkg-config \
        python3 \
        python3-jinja2 \
        zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

# Pinned to release 2026-12-18.9, the first series with the Mistral 5 (NemoChonk) family; the model's
# artifacts name 2026-12-18.7 or later. Never float on a tag or branch: bump the sha deliberately and
# re-run the eval.
ARG NINFER_ALL_COMMIT=dd1533c3feeccc8ee14a91c37e4576544b78dfe0
WORKDIR /src
RUN git init -q \
    && git remote add origin https://github.com/iamwavecut/ninfer-all \
    && git fetch -q --depth 1 origin "${NINFER_ALL_COMMIT}" \
    && git checkout -q FETCH_HEAD \
    && test "$(git rev-parse HEAD)" = "${NINFER_ALL_COMMIT}"

# Capped at NINFER_BUILD_JOBS parallel jobs instead of one per core, to keep the build host's power
# draw modest. build-native.sh fetches the pinned FFmpeg, dav1d and Mbed TLS release archives and
# links them in statically.
ARG NINFER_BUILD_JOBS=8
RUN export NINFER_CUDA_ARCH=120a NINFER_TESTS=OFF NINFER_MULTICALL=ON NINFER_JOBS="${NINFER_BUILD_JOBS}" \
        NINFER_BUILD_DIR=/build \
    && scripts/build-native.sh configure \
    && scripts/build-native.sh target ninfer-multicall \
    && docker/stage-dist.sh /build 120a /dist \
    && while read -r package; do \
         printf '%s=%s\n' "$package" "$(dpkg-query -W -f '${Version}' "$package")"; \
       done < /dist/packages/sm120a.txt > /dist/packages.pinned \
    && cat /dist/packages.pinned

# ubuntu:26.04
FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd

ARG DEBIAN_FRONTEND=noninteractive
COPY --from=build /dist/packages.pinned /tmp/packages.pinned
RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates curl \
    && curl -fsSLo /tmp/cuda-keyring.deb \
       https://developer.download.nvidia.com/compute/cuda/repos/ubuntu2604/x86_64/cuda-keyring_1.1-1_all.deb \
    && dpkg -i /tmp/cuda-keyring.deb \
    && apt-get update \
    && while IFS='=' read -r package version; do \
         dpkg-query -W "$package" >/dev/null 2>&1 || printf '%s=%s\n' "$package" "$version"; \
       done < /tmp/packages.pinned > /tmp/packages.missing \
    && cat /tmp/packages.missing \
    && xargs --no-run-if-empty apt-get install --yes --no-install-recommends < /tmp/packages.missing \
    && find /usr/local -name 'libcublas.so.*' -printf '%h\n' | sort -u > /etc/ld.so.conf.d/ninfer-cuda.conf \
    && ldconfig \
    && apt-get purge --yes cuda-keyring curl \
    && apt-get autoremove --yes \
    && rm -rf /var/lib/apt/lists/* /tmp/packages.pinned /tmp/packages.missing /tmp/cuda-keyring.deb

COPY --from=build --chmod=0755 /dist/bin/sm120a/ninfer-multicall /opt/ninfer/ninfer-multicall
RUN ln -s /opt/ninfer/ninfer-multicall /usr/local/bin/ninfer \
    && ln -s /opt/ninfer/ninfer-multicall /usr/local/bin/ninfer-serve
# GeForce cards keep CUDA processes at P2 memory clocks; this driver application profile gives the
# engine's processes P0 (upstream docs/gpus.md#geforce-memory-clocks).
COPY --from=build /src/scripts/nvidia-application-profile.json \
     /etc/nvidia/nvidia-application-profiles-rc.d/50-ninfer

ENV NVIDIA_DRIVER_CAPABILITIES=compute,utility \
    NVIDIA_REQUIRE_CUDA="cuda>=13.0"
WORKDIR /workspace
EXPOSE 8080
STOPSIGNAL SIGTERM

CMD ["ninfer-serve", "--help"]
