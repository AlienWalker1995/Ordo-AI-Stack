# Blender MCP server: headless Blender behind MCP tools (see README.md).
#
# "Pin, don't float": the base image is pinned by digest, Blender by version and checksum, and the
# 3MF add-on by version and checksum. To move to another release, change a BLENDER_* or THREEMF_*
# group together (Blender's checksum is in the release folder's .sha256 file; the add-on's is its
# `archive_hash` on extensions.blender.org) and rebuild: the build runs blender_mcp/selfcheck.py
# against the new release and fails if a tool no longer works.

# ubuntu:24.04
FROM ubuntu@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391 AS download
ARG BLENDER_SERIES=5.2
ARG BLENDER_VERSION=5.2.5
ARG BLENDER_SHA256=6a93f1316ea794dec3027129fbc05f48b368184be25a8f993dd0301a6020a204
ARG THREEMF_VERSION=2.7.8
ARG THREEMF_SHA256=403f2eee3f34926ea78ad67c08d96318102b02a4d82494d4dab283f51f6f2fb9
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl xz-utils \
 && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL -o /tmp/blender.tar.xz \
      "https://download.blender.org/release/Blender${BLENDER_SERIES}/blender-${BLENDER_VERSION}-linux-x64.tar.xz" \
 && echo "${BLENDER_SHA256}  /tmp/blender.tar.xz" | sha256sum -c - \
 && mkdir /opt/blender \
 && tar -xJf /tmp/blender.tar.xz -C /opt/blender --strip-components=1 \
 && rm /tmp/blender.tar.xz
# Blender reads no 3MF on its own. This is the 3MF add-on from Blender's extensions platform,
# which serves an archive under its own SHA-256.
RUN curl -fsSL -o /opt/threemf-io.zip \
      "https://extensions.blender.org/download/sha256:${THREEMF_SHA256}/add-on-threemf-io-v${THREEMF_VERSION}.zip" \
 && echo "${THREEMF_SHA256}  /opt/threemf-io.zip" | sha256sum -c -

FROM ubuntu@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391
ARG BLENDER_VERSION=5.2.5
LABEL org.opencontainers.image.title="blender-mcp" \
      org.opencontainers.image.description="Headless Blender MCP server for the Ordo stack" \
      org.opencontainers.image.source="https://projects.blender.org/blender/blender" \
      org.opencontainers.image.licenses="GPL-3.0-or-later" \
      org.opencontainers.image.version="${BLENDER_VERSION}"
# The root filesystem is read-only at run time (plugin.yaml `hardened: true`): no bytecode cache.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# The shared libraries Blender links against and its release does not ship. It is a desktop
# program, so they include window-system libraries, although no window is ever opened.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      python3 python3-venv \
      libx11-6 libxext6 libxi6 libxxf86vm1 libxfixes3 libxrender1 libxkbcommon0 libsm6 libice6 \
      libgl1 libegl1 libgomp1 \
 && rm -rf /var/lib/apt/lists/*
COPY --from=download /opt/blender /opt/blender
# Install the add-on where the server points Blender at run time (BLENDER_USER_RESOURCES). The
# folder is read-only then, so it is installed here, once, and made readable by the run-time user.
RUN --mount=type=bind,from=download,source=/opt/threemf-io.zip,target=/opt/threemf-io.zip \
    BLENDER_USER_RESOURCES=/opt/blender-user /opt/blender/blender --background --factory-startup --offline-mode \
      --command extension install-file --repo user_default --enable /opt/threemf-io.zip \
 && test -d /opt/blender-user/extensions/user_default/ThreeMF_io \
 && chmod -R a+rX /opt/blender-user
WORKDIR /app
COPY requirements.txt .
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt
ENV PATH=/opt/venv/bin:$PATH
COPY server.py ./
COPY blender_mcp/ blender_mcp/
# /files is the mount point of the shared files folder. The base image's `ubuntu` user is uid 1000,
# the uid the stack's data folders use.
RUN mkdir /files && chown 1000:1000 /files
USER 1000:1000
# Prove, as the run-time user, that every tool works with this Blender and this add-on.
RUN python -m blender_mcp.selfcheck
EXPOSE 9000
CMD ["python", "server.py"]
