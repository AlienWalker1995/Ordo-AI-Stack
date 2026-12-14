# python:3.12-slim
FROM python@sha256:3d5ed973e45820f5ba5e46bd065bd88b3a504ff0724d85980dcd05eab361fcf4
# The root filesystem is read-only at run time (plugin.yaml `hardened: true`): no bytecode cache.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
# /state is the mount point of the state volume (the pinned printer certificate). Created and
# owned here so the named volume starts out writable by the unprivileged user.
RUN useradd -m -u 1000 appuser && mkdir /state /files && chown appuser:appuser /state
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py secret_env.py ./
COPY bambu_printer/ bambu_printer/
USER 1000:1000
EXPOSE 9000
CMD ["python", "server.py"]
