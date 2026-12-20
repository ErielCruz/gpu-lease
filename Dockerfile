FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends openssh-client ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# The deployment runs this container as UID/GID 1000 (compose `user: "1000:1000"`).
# OpenSSH aborts with "No user exists for uid 1000" when the current uid has no
# passwd entry, so give it one.
RUN groupadd --gid 1000 app \
 && useradd --uid 1000 --gid app --create-home --shell /usr/sbin/nologin app
ENV HOME=/home/app

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY gpu_lease ./gpu_lease
COPY . ./
RUN pip install --no-cache-dir ".[mcp]" && \
    if [ -d wheels ] && ls wheels/*.whl >/dev/null 2>&1; then pip install --no-cache-dir wheels/*.whl; fi

ENV GPU_LEASE_BIND_HOST=0.0.0.0 \
    GPU_LEASE_ALLOW_ANY_BIND=1

EXPOSE 8090
CMD ["gpu-lease", "serve"]
