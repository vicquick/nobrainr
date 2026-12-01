# unclecode/crawl4ai + security updates, until upstream publishes a newer tag.
#
# Why: 0.9.5 is the latest upstream tag, but Trivy (2026-10-23) counts 42
# fixable CRITICAL in it: stale Debian packages, pillow 12.3 / PyJWT 2.10.1 /
# certifi in site-packages, and lockfiles of an older crawl4ai in the source
# checkout /tmp/project, which nothing reads at runtime.
#
# 2026-11-15: the patched image still showed 2 CRITICAL / 8 HIGH (running
# upstream image: 27 / 224). Four were packages not yet in the list (brotli,
# dnspython, filelock, soupsieve); the rest (certifi, msgpack, urllib3,
# setuptools) are the copies pip and setuptools carry inside themselves, so
# pip and setuptools are upgraded first. The smoke test selects with bs4,
# because soupsieve moves a major version.
#
# 2026-12-01: base raised to 0.9.6 (latest upstream, 20.11.); the running
# upstream 0.9.6 image shows 41 CRITICAL / 281 HIGH in the nightly Trivy.
# Since this Dockerfile is the production build path (Coolify builds it on
# every change under docker/crawl4ai), the base is pinned by digest and every
# pip package by exact version + hash (requirements-patch.txt, versions at
# least 72 h old on PyPI when chosen). setuptools stays on 81.x: 82+ dropped
# pkg_resources (broke chatterbox-tts on 16.11.).
#
# apt-get upgrade lifts redis-server (8.10 → 8.12); its postinst hands
# /var/lib/redis and /var/log/redis back to redis:redis, but supervisord runs
# redis as appuser here (upstream chowns them to appuser) → "FATAL CONFIG FILE
# ERROR ... Permission denied", redis gave up (first Coolify build, 01.12.).
# So ownership is restored after the upgrade and checked in the build.
FROM unclecode/crawl4ai:0.9.6@sha256:4603d7c4d69769673dfa1214fa9abbcac2a874d4d9af07d784782af528b65c68

USER root
COPY requirements-patch.txt /tmp/requirements-patch.txt
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y \
 && rm -rf /var/lib/apt/lists/* /tmp/project \
 && chown -R appuser:appuser /var/lib/redis /var/log/redis \
 && test "$(stat -c %U /var/lib/redis)" = appuser \
 && pip install --no-cache-dir --no-deps --require-hashes -r /tmp/requirements-patch.txt \
 && rm -f /tmp/requirements-patch.txt \
 && pip check \
 && python -c "import importlib.metadata as m, crawl4ai, PIL, jwt, brotli, bs4, soupsieve; print('crawl4ai', m.version('Crawl4AI'), '| pillow', PIL.__version__, '| pyjwt', jwt.__version__, '| soupsieve', soupsieve.__version__); print(bs4.BeautifulSoup('<p class=a>x</p>', 'html.parser').select_one('p.a').text)"
USER appuser

# Upstream's check runs `redis-cli ping > /dev/null` without the password: redis
# answers NOAUTH and redis-cli still exits 0 (measured 01.12. in the running
# container: rc 0), so the check only notices a redis that is completely gone.
# This one authenticates and needs a literal PONG, then the API health endpoint
# (measured in the running container: rc 0; wrong password or no redis: rc 1).
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
  CMD bash -c 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli -h 127.0.0.1 ping | grep -qx PONG && curl -fsS -o /dev/null http://localhost:11235/health'
