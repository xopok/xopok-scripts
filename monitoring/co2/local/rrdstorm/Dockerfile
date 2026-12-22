# syntax=docker/dockerfile:1

FROM debian:trixie-slim AS renderer

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        python3 \
        rrdtool \
        fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY --chmod=0755 svg_server.py /app/svg_server.py

# Pre-generate static dashboard HTML pages at image build time (zero runtime writes)
RUN python3 /app/svg_server.py --generate-html /var/www/html

ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    XDG_CACHE_HOME=/tmp/fontconfig-cache

USER www-data
EXPOSE 18089
ENTRYPOINT ["python3", "/app/svg_server.py", "--host", "0.0.0.0", "--port", "18089", "--rrddata", "/rrd"]


FROM debian:trixie-slim AS web

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        lighttpd \
    && rm -rf /var/lib/apt/lists/* \
    && rm -rf /var/www/html/*

COPY --chmod=0644 lighttpd.conf /etc/lighttpd/lighttpd.conf
COPY --from=renderer /var/www/html /var/www/html

USER www-data
EXPOSE 8080
ENTRYPOINT ["/usr/sbin/lighttpd", "-D", "-f", "/etc/lighttpd/lighttpd.conf"]
