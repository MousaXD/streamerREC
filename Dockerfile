# Build only the Python CFFI wrapper against a verified upstream static
# curl-impersonate release with zstd 1.6.0. No compiler or input archives
# enter the final recorder image. The reviewed native asset is amd64-only.
FROM python:3.12.16-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b AS curl-native-builder
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /tools
COPY fixed_curl_build.py fixed_curl_inputs.py curl_content_policy.py ./
RUN python -B fixed_curl_build.py fetch /inputs
RUN --network=none python -B fixed_curl_build.py build /inputs /build /out

FROM python:3.12.16-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b
LABEL org.opencontainers.image.title="StreamRec" \
      org.opencontainers.image.description="Self-hosted live stream recorder with web UI" \
      org.opencontainers.image.source="https://github.com/MousaXD/streamerREC" \
      org.opencontainers.image.licenses="MIT"
# Debian 13 security fixes verified against the public security index. Use
# minimum versions (not stale exact pins) so later security updates can apply.
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl \
    && apt-get install -y --no-install-recommends --only-upgrade \
        libzstd1 libssl3t64 openssl openssl-provider-legacy login.defs passwd \
    && for spec in libzstd1=1.5.7+dfsg-1+deb13u1 \
        libssl3t64=3.5.10-1~deb13u1 openssl=3.5.10-1~deb13u1 \
        openssl-provider-legacy=3.5.10-1~deb13u1 \
        login.defs=1:4.17.4-2+deb13u1 passwd=1:4.17.4-2+deb13u1; do \
        installed="$(dpkg-query -W -f='${Version}' "${spec%%=*}")" \
        && dpkg --compare-versions "$installed" ge "${spec#*=}" || exit 1; \
    done \
    && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*
# Verified against the immutable release asset digest in GitHub's release metadata.
# 2026.12.06 removes Authorization/Proxy-Authorization on urllib redirects.
ARG YTDLP_VERSION=2026.12.06
ARG YTDLP_SHA256=72dc239eb5d7706361f166198753981d5353ef2d44672d0a5034a57ce595b26d
RUN curl --fail --location --proto '=https' --proto-redir '=https' \
    "https://github.com/yt-dlp/yt-dlp/releases/download/${YTDLP_VERSION}/yt-dlp" -o /usr/local/bin/yt-dlp \
    && echo "${YTDLP_SHA256}  /usr/local/bin/yt-dlp" | sha256sum -c - \
    && chmod 0755 /usr/local/bin/yt-dlp
WORKDIR /app
COPY requirements.lock .
# The base includes pip outside requirements.lock. Upgrade to the verified
# public wheel before resolving the locked application dependencies.
RUN printf '%s\n' 'pip==26.3 --hash=sha256:f3b60b20ffaadd4415ed7957212a38ac63fa4c5fa375bd0f4a797777940fad13' \
    | python -m pip install --no-cache-dir --require-hashes --no-deps --only-binary=:all: -r /dev/stdin
COPY main.py tiktok_capture.py bigo.py bigo_recorder.py capture_evidence.py network_policy.py live_features.py recording_library.py media_metadata.py tiktok_viewers.py backup_bridge.py state_store.py recovery.py library_annotations.py highlight_suggestions.py transcript_tools.py engagement.py euler_events.py local_signer_events.py chat_replay.py index.html curl_content_policy.py fixed_curl_build.py fixed_curl_inputs.py operations_runtime.py capture_policy.py dashboard_updates.py storage_insights.py ./
# Keep the official cross-platform lock for host tests. For this exact Linux
# build, replace only the curl-cffi artifact with the verified local wheel.
# Retain build provenance and upstream notices; keep HTTP containment too.
RUN --mount=type=bind,from=curl-native-builder,source=/out,target=/fixed-curl,ro \
    python -B fixed_curl_build.py install /fixed-curl requirements.lock /app/fixed-curl-provenance \
    && python -B curl_content_policy.py --apply-build-only && python -m pip check
RUN mkdir -p /recordings && groupadd -g 999 streamrec \
    && useradd --system --uid 999 --gid 999 --home-dir /app --shell /usr/sbin/nologin streamrec \
    && chown streamrec:streamrec /recordings
USER streamrec
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
  CMD curl -sf --noproxy '*' http://localhost:8080/api/health || exit 1
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080", "--limit-concurrency", "20", "--timeout-keep-alive", "10"]
