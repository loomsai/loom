#!/usr/bin/env bash
# jvm_env.sh <command...>: run a JVM build command with the job's relay wired into
# each JVM tool, then exec it. Maven reads no proxy variable: it gets the relay as
# settings.xml proxies under $HOME/.m2, with user.home pointed at $HOME (the JVM takes
# user.home from the password database, whose home a sandboxed job cannot see). The
# JVM's own downloads (the Maven wrapper's downloader, coursier) read the
# http(s).proxyHost system properties, which sbt's JVM gets in SBT_OPTS with its heap
# (unless the root's .jvmopts or .sbtopts sets one), user.home and a temporary
# directory (JVM_TMP, else TMPDIR). Only the sandbox's relay form is wired
# (http://127.0.0.1:<port>), and a file is written into HOME only when JVM_OWN_HOME
# says HOME belongs to this pass. Gradle gets its settings as the gradle.properties of
# GRADLE_USER_HOME, which the harness always points at a directory the pass owns:
# no daemon, Kotlin compiled inside the build JVM, the build JVM's options (the
# repository's own org.gradle.jvmargs, JVM_GRADLE_JVMARGS, with the tier's heap when
# it sets none), and the relay.
set -euo pipefail
JVM_TMP=${JVM_TMP:-${TMPDIR:-/tmp}}
JVM_PROXY=""
host=""
port=""
if [[ "${HTTPS_PROXY:-}" =~ ^http://127\.0\.0\.1:([0-9]+)/?$ ]]; then
  host=127.0.0.1
  port=${BASH_REMATCH[1]}
  JVM_PROXY="-Dhttp.proxyHost=$host -Dhttp.proxyPort=$port -Dhttps.proxyHost=$host -Dhttps.proxyPort=$port"
  if [[ "${JVM_OWN_HOME:-}" == "1" ]]; then
    mkdir -p "$HOME/.m2"
    cat >"$HOME/.m2/settings.xml" <<EOF
<settings>
  <proxies>
    <proxy><id>relay-https</id><active>true</active><protocol>https</protocol><host>$host</host><port>$port</port></proxy>
    <proxy><id>relay-http</id><active>true</active><protocol>http</protocol><host>$host</host><port>$port</port></proxy>
  </proxies>
</settings>
EOF
  fi
elif [[ -n "${HTTPS_PROXY:-}" ]]; then
  echo "jvm_env: HTTPS_PROXY is not the sandbox relay; it is not wired into Maven, Gradle or sbt" >&2
fi
MAVEN_OPTS="${MAVEN_OPTS:+$MAVEN_OPTS }${JVM_PROXY:+$JVM_PROXY }-Duser.home=$HOME"
if [[ -n "${GRADLE_USER_HOME:-}" ]]; then
  # Written every run: a relay or a heap from an earlier run must not outlive it. The
  # user home's file wins over the repository's, so its jvmargs start from the
  # repository's value; the single-use build JVM Gradle forks reads no GRADLE_OPTS.
  mkdir -p "$GRADLE_USER_HOME"
  jvmargs=${JVM_GRADLE_JVMARGS:-}
  [[ " $jvmargs" == *" -Xmx"* ]] || jvmargs="${jvmargs:+$jvmargs }-Xmx${JVM_HEAP_MB:-4096}m"
  jvmargs="$jvmargs -Duser.home=$HOME -Djava.io.tmpdir=$JVM_TMP"
  {
    echo "org.gradle.daemon=false"
    echo "kotlin.compiler.execution.strategy=in-process"
    printf 'org.gradle.jvmargs=%s\n' "$jvmargs"
    if [[ -n "$JVM_PROXY" ]]; then
      printf 'systemProp.http.proxyHost=%s\nsystemProp.http.proxyPort=%s\nsystemProp.https.proxyHost=%s\nsystemProp.https.proxyPort=%s\n' \
        "$host" "$port" "$host" "$port"
    fi
  } >"$GRADLE_USER_HOME/gradle.properties"
fi
# the client JVM: the wrapper's download, and the build itself when Gradle does not fork
GRADLE_OPTS="${GRADLE_OPTS:+$GRADLE_OPTS }${JVM_PROXY:+$JVM_PROXY }-Duser.home=$HOME -Djava.io.tmpdir=$JVM_TMP"
export GRADLE_OPTS
# own_heap <file> <option>: <file> in this directory, the sbt root's, passes <option>, its
# comments cut as sbt's launcher cuts them
own_heap() {
  [[ -f "$1" && " $(sed '/^#/d;s/[[:space:]]\{1,\}#.*//' "$1") " =~ [[:space:]]$2 ]]
}
# The launcher puts .jvmopts and the -J options of .sbtopts before SBT_OPTS, and the JVM
# keeps the last -Xmx, so the tier's heap would replace one the repository sets there: it
# is left out then, as Maven keeps a .mvn/jvm.config heap. (-mem in .sbtopts already
# drops SBT_OPTS's.)
SBT_HEAP=" -Xmx${JVM_HEAP_MB:-4096}m"
if own_heap .jvmopts -Xmx || own_heap .sbtopts -J-Xmx; then SBT_HEAP=""; fi
SBT_OPTS="${SBT_OPTS:+$SBT_OPTS }${JVM_PROXY:+$JVM_PROXY }-Duser.home=$HOME -Djava.io.tmpdir=$JVM_TMP$SBT_HEAP"
# sbt makes its boot server socket's directory under XDG_RUNTIME_DIR, else under
# java.io.tmpdir, and stops when it cannot. Unset, it stays in JVM_TMP, which the job
# writes: <rw>/jtmp in the worker's job, with the sandbox or without, and in a run that
# names a heap; else TMPDIR, /tmp under bwrap and the scratch directory under Seatbelt. An
# inherited value can name a directory the job cannot write. build_root_sbt's
# -Dsbt.server.forcestart=true runs the build without the socket where its path is too
# long for a socket's name.
unset XDG_RUNTIME_DIR
export MAVEN_OPTS SBT_OPTS
exec "$@"
