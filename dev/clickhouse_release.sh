#!/usr/bin/env bash
# Print the exact image of one ClickHouse release, as
# clickhouse/clickhouse-server:<major>.<minor>.<patch>.<build>, read from the
# registry without pulling. With no argument it is the release
# clickhouse/clickhouse-server:latest names now; with `oldest`, the newest patch
# release of the oldest minor Loom runs on. A CI run and a release bundle take
# one release this way, so a tag moving mid-run splits nothing.
set -euo pipefail

tag=latest
shape='^[0-9]+(\.[0-9]+){3}$'
case "${1:-}" in
  "") ;;
  oldest)
    # The floor has one home, the line `MIN_VERSION = (<major>, <minor>)`. sed
    # reads it: the job that runs this script installs no Python dependency.
    preflight="$(dirname "$0")/../server/core/schema/preflight.py"
    tag=$(sed -n 's/^MIN_VERSION = (\([0-9][0-9]*\), \([0-9][0-9]*\))$/\1.\2/p' "$preflight")
    if ! [[ $tag =~ ^[0-9]+\.[0-9]+$ ]]; then
      echo "$preflight holds no line 'MIN_VERSION = (<major>, <minor>)'" >&2
      exit 1
    fi
    # A minor's tag that names a release of another minor is refused.
    shape="^${tag/./\\.}(\\.[0-9]+){2}\$"
    ;;
  *)
    echo "usage: $0 [oldest]" >&2
    exit 2
    ;;
esac

# Docker Hub fails a lookup now and then; three tries, a few seconds apart.
for attempt in 1 2 3; do
  if version=$(docker buildx imagetools inspect "clickhouse/clickhouse-server:$tag" \
    --format '{{ index (index .Image "linux/amd64").Config.Labels "com.clickhouse.build.version" }}'); then
    break
  fi
  [ "$attempt" -eq 3 ] && exit 1
  sleep $((attempt * 5))
done
if ! [[ $version =~ $shape ]]; then
  echo "clickhouse/clickhouse-server:$tag names no release version: '$version'" >&2
  exit 1
fi
echo "clickhouse/clickhouse-server:$version"
