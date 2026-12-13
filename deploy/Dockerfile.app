ARG XCLAW_BASE_IMAGE=xclaw-base:local
ARG PYPI_INDEX_URL
FROM ${XCLAW_BASE_IMAGE}

USER root
# Replace the source tree so files removed at the deployed ref cannot survive.
RUN --mount=type=bind,source=src,target=/tmp/xclaw-src \
    rm -rf /app/src && cp -a /tmp/xclaw-src /app/src
COPY README.md /app/README.md
ENV PYTHONPATH=/app/src
USER xclaw
