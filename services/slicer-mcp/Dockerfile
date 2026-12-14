# Slicer MCP server: Bambu Studio's command line behind MCP tools (see README.md).
#
# "Pin, don't float": the base image is pinned by digest and Bambu Studio by release and checksum.
# To move to another release, change the three BAMBU_STUDIO_* values together (the checksum is the
# asset's sha256 on the release page) and rebuild: the build runs slicer_mcp/selfcheck.py against
# the new release's profiles and fails if they no longer resolve or slice as expected.

# ubuntu:24.04 (the release asset is built for it)
FROM ubuntu@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391 AS slicer
ARG BAMBU_STUDIO_VERSION=v02.09.02.65
ARG BAMBU_STUDIO_ASSET=BambuStudio_ubuntu24.04-v02.09.02.65-20261208142859.AppImage
ARG BAMBU_STUDIO_SHA256=7a94fed5e851157dd6ec18877a7657dd6d6407284c592736d3144555ed5bc04c
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*
# The release is an AppImage: an archive with a launcher in front. Unpacked here (no FUSE needed),
# so the final image holds the plain program files and none of the download tools. The unpacked
# folder is private to root; the server runs as another user, so it is made readable.
RUN curl -fsSL -o /tmp/bambu-studio.AppImage \
      "https://github.com/bambulab/BambuStudio/releases/download/${BAMBU_STUDIO_VERSION}/${BAMBU_STUDIO_ASSET}" \
 && echo "${BAMBU_STUDIO_SHA256}  /tmp/bambu-studio.AppImage" | sha256sum -c - \
 && chmod +x /tmp/bambu-studio.AppImage \
 && cd /opt && /tmp/bambu-studio.AppImage --appimage-extract >/dev/null \
 && mv /opt/squashfs-root /opt/bambustudio \
 && chmod -R a+rX /opt/bambustudio \
 && rm /tmp/bambu-studio.AppImage

FROM ubuntu@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391
ARG BAMBU_STUDIO_VERSION=v02.09.02.65
LABEL org.opencontainers.image.title="slicer-mcp" \
      org.opencontainers.image.description="Slicer MCP server for the Ordo stack (Bambu Studio command line)" \
      org.opencontainers.image.source="https://github.com/bambulab/BambuStudio" \
      org.opencontainers.image.licenses="AGPL-3.0" \
      org.opencontainers.image.version="${BAMBU_STUDIO_VERSION}"
# The root filesystem is read-only at run time (plugin.yaml `hardened: true`): no bytecode cache.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# The shared libraries the slicer binary links against and the release does not ship. It is a
# desktop program, so they include the GUI toolkit, although slicing opens no window.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      python3 python3-venv \
      libgl1 libegl1 libgtk-3-0t64 libwebkit2gtk-4.1-0 libgstreamer1.0-0 libgstreamer-plugins-base1.0-0 \
      libfontconfig1 libdbus-1-3 libwayland-client0 libwayland-server0 \
 && rm -rf /var/lib/apt/lists/*
COPY --from=slicer /opt/bambustudio /opt/bambustudio
WORKDIR /app
COPY requirements.txt .
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt
ENV PATH=/opt/venv/bin:$PATH
COPY server.py ./
COPY slicer_mcp/ slicer_mcp/
# /files is the mount point of the shared files folder. The base image's `ubuntu` user is uid 1000,
# the uid the stack's data folders use.
RUN mkdir /files && chown 1000:1000 /files
USER 1000:1000
# Prove, as the run-time user, that this release's presets resolve and that a slice verifies.
RUN python -m slicer_mcp.selfcheck
EXPOSE 9000
CMD ["python", "server.py"]
