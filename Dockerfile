FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends openssh-client ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY gpu_lease ./gpu_lease
COPY wheels ./wheels
RUN pip install --no-cache-dir . ./wheels/*.whl

ENV GPU_LEASE_BIND_HOST=0.0.0.0 \
    GPU_LEASE_ALLOW_ANY_BIND=1

EXPOSE 8090
CMD ["gpu-lease", "serve"]
