"""Facts of the git checkout a `loom docs`, `loom rename-plan`, `loom why`,
`loom catch-up` or `loom pr decisions` command runs in, read with `git` itself, the
comparison of a marked repository section with the checkout's copy, and the rule a
repository reference, read from git or typed, is read by.

Each read answers None or '' where git is missing, slow, or the directory is not a
checkout: a command then acts as it would outside one."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from loom import _invisible
from loom._section_split import hashed_sections, text_sha256

GIT_TIMEOUT_S = 1.0  # one read of local refs or config; a hung git never holds a command
LIST_TIMEOUT_S = 30.0  # a listing of a large checkout's files or changes, or a walk of its history
# One walk of the history near HEAD (the remote branches holding it, a merge base) or a
# diff of one file: a command that reads where its lines are waits no longer.
NEAR_TIMEOUT_S = 5.0
# A larger file is not read, so its sections are not compared.
LOCAL_FILE_MAX_BYTES = 1024 * 1024
# A commit as a person or the server names one; any other text is never passed to git,
# which would read one starting with '-' as an option.
COMMIT = re.compile(r"[0-9a-fA-F]{7,40}")
# The remote-helper prefixes (`<helper>::`) a value starts with: any number, none too.
HELPER_PREFIX = r"(?:[a-z0-9+.-]+::)*"
# The prefixes alone: the pattern matches at the start of every value, the empty text
# where the value starts with none.
HELPERS = re.compile(HELPER_PREFIX, re.IGNORECASE)
# A URL's scheme, after any remote-helper prefixes. `user@host:path` has no scheme and
# holds an SSH login name alone.
SCHEME = re.compile(HELPER_PREFIX + r"[a-z][a-z0-9+.-]*://", re.IGNORECASE)
# The user info of the authority that follows: all of it up to its last `@`.
USER = re.compile(r"[^/?#]*@")
# A host and a `:` followed by anything but a port (a run of digits, an empty one too,
# that ends the authority): the `:` stands inside a user info that holds a raw `/`, `?`
# or `#`, which ends at the next `@`. A `[` that opens the authority starts a host in
# brackets, read whole with the `:` it holds; anywhere else it is a character of the run.
NO_PORT = re.compile(r"(?:\[[^\]/?#@]*\]|(?!\[)[^/?#@:]*):(?![0-9]*(?:[/?#]|$))[^@]*@")
# A host in brackets, after what a login that holds an `@` leaves before it: read whole,
# with the `:` it holds.
BRACKETED = re.compile(r"(?:[^@/:\[]*@)*\[[^\]/?#@]*\]")
# What a path on the machine starts with, after the remote-helper prefixes (`_address`):
# `file://` in any letter case, `/`, `~/`, `./`, `../`, or one letter followed by `:`
# and a `/` or a `\`. No host is `~`; an owner that starts with one stands after a
# host. git reads a value with no `:` before its first `/` as a path, so such a value
# is one too where its login, the text up to its first `@` that the reduction cuts,
# stands right before `/`, `~/`, `./` or `../`, or holds a `\`: the cut would leave
# the folders that follow it. With a `:` before the first `/` the value names a host.
LOCAL_PATH = re.compile(
    r"file://|(?:~|\.\.?)?/|[a-z]:[\\/]"
    r"|(?![^/:]*:)(?:[^@/]+@(?:~|\.\.?)?/|[^@/\\]*\\[^@/]*@)",
    re.IGNORECASE,
)
# A percent-encoded `@`, `?` or `#`, with hex digits in either case: that character in
# another spelling, so a reference that holds one in a part has no more identity than
# one that holds the character.
ESCAPED = re.compile(r"%(?:40|3f|23)", re.IGNORECASE)
# What the checkout's copy of a section means, as tests/fixtures/checkout_compare/cases.json
# pins it for this module and the file hook.
Verdict = Literal["equal", "different", "predates", "changes", "still_names"]


def run_git(
    args: Sequence[str], cwd: str | None, timeout: float = GIT_TIMEOUT_S
) -> tuple[int, bytes] | None:
    """`git <args>`'s exit code and standard output; None when git is missing or does not
    finish within `timeout` seconds."""
    try:
        done = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.returncode, done.stdout


def git(args: Sequence[str], cwd: str | None = None, timeout: float = GIT_TIMEOUT_S) -> str | None:
    """`git <args>`'s standard output without its line end; None when git is missing, does
    not finish within `timeout` seconds, exits non-zero or prints what does not decode (a
    path or remote URL that is not UTF-8)."""
    done = run_git(args, cwd, timeout)
    if done is None or done[0] != 0:
        return None
    try:
        return done[1].decode("utf-8").rstrip("\n")
    except UnicodeDecodeError:
        return None


def toplevel(cwd: str | None = None) -> str | None:
    """The root of the checkout holding `cwd`, a name that is not UTF-8 decoded as the
    file system's (`os.fsdecode`); None outside one."""
    done = run_git(["rev-parse", "--show-toplevel"], cwd)
    if done is None or done[0] != 0:
        return None
    return os.fsdecode(done[1].rstrip(b"\n")) or None


def without_user_info(reference: str) -> str:
    """A git remote as git prints it, or a repository reference a person typed, as Loom
    reads it: every character that renders as nothing removed wherever it stands, the
    white space around the value stripped, then the user info of a URL with a scheme,
    which can be a credential, cut after any remote-helper prefixes. The cut takes the
    authority up to its last `@`; when the authority that remains holds no `@` and a `:`
    followed by anything but a port, it takes the text through the next `@` (a user info
    that holds a raw `/`, `?` or `#`); and it repeats until nothing more is cut. Such a
    user info is kept where it reads as a host and a path: with no `:` before the `/`,
    `?` or `#`, with digits alone or nothing between the `:` and it, or opening with a
    `[` that does not close right before the `:`. A value is read as a URL only when it
    starts with its scheme (after any remote-helper prefix); any other text, a
    `user:password@host/owner/name` without a scheme included, is kept as written.
    Nothing else of the value changes, and the value is read in one pass. The server
    reads a reference by the same rule (`without_user_info` in
    server/code/domain/index/remote.py). An option of this package's commands that takes
    a repository reference declares this as its `type`, so what a command reduces and
    compares is the value read here; what it sends and prints is what names the
    repository in that value (`repo_sent`, or the host and path or the `owner_name` a
    lookup asks by), and nothing of a value that names none and holds `://`, an `@`,
    a `?` or a `#`, written or percent-encoded, or a `\\`, or is a path on the machine.
    A command whose operation resolves the repository from the value alone sends and
    prints the value read here in place of a reduction that holds a `:` after its
    host, or that the server reads as another repository, or as none (`repo_sent`)."""
    value = _invisible.strip(reference).strip()
    scheme = SCHEME.match(value)
    if scheme is None:
        return value
    at = scheme.end()
    # Each cut starts where the last one ended: the value is never rebuilt.
    while cut := USER.match(value, at) or NO_PORT.match(value, at):
        at = cut.end()
    return value[: scheme.end()] + value[at:]


def origin_repo(cwd: str | None = None) -> str:
    """The URL of the checkout's `origin` remote as `without_user_info` reads it; ''
    outside a checkout or without that remote. A command sends and prints what
    `repo_sent` gives for it, or the host and path or the `owner_name` a lookup asks
    by."""
    return without_user_info(git(["config", "--get", "remote.origin.url"], cwd) or "")


def push_remote(root: str, branch: str) -> str:
    """The remote `branch` is pushed to, as `canonical_remote` gives its push URL: the one
    git resolves for a push (`branch.<name>.pushRemote`, `remote.pushDefault`, then the
    `branch.<name>.remote` that `git push -u` sets), a remote's name or a URL; '' when git
    names none, or that remote names no repository."""
    name = git(["for-each-ref", "--format=%(push:remotename)", f"refs/heads/{branch}"], root)
    url = git(["remote", "get-url", "--push", "--", name], root) if name else None
    # A name no remote holds is a URL, as `gh pr checkout` sets for a fork's PR
    return canonical_remote(url or name or "")


def trunk_ref(root: str | None = None) -> str:
    """The ref the checkout's trunk is read at: `origin/HEAD`'s target, else `origin/main`
    when that ref exists, else `main`."""
    head = git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], root)
    if head:
        return head
    if git(["rev-parse", "--verify", "--quiet", "refs/remotes/origin/main"], root) is not None:
        return "origin/main"
    return "main"


def branch_base(root: str, base: str, timeout: float = LIST_TIMEOUT_S) -> str | None:
    """The commit HEAD and `base` share; None when the checkout does not hold `base` or the
    history down to it (a shallow clone), or git does not answer within `timeout` seconds."""
    if base.startswith("-"):  # a ref git would read as an option
        return None
    return git(["merge-base", "HEAD", base], root, timeout) or None


def _paths(listing: str | None) -> list[str] | None:
    return None if listing is None else [p for p in listing.split("\0") if p]


def changed_files(root: str, since: str) -> list[str] | None:
    """The files of the checkout at `root` added or changed since commit `since`, the
    working tree's changes included and deletions left out, then the untracked files git
    does not ignore; paths from the root. None when git cannot list them."""
    changed = _paths(
        git(
            ["diff", "--name-only", "--no-renames", "--diff-filter=d", "-z", since],
            root,
            LIST_TIMEOUT_S,
        )
    )
    untracked = listed_files(root, others_only=True)
    if changed is None or untracked is None:
        return None
    return list(dict.fromkeys([*changed, *untracked]))


def listed_files(
    cwd: str | None, paths: Sequence[str] = (), *, others_only: bool = False
) -> list[str] | None:
    """The files of the checkout holding `cwd` that git tracks or would (untracked and not
    ignored), at or under `paths` (from `cwd`; all of them for none), as paths from the
    checkout root. `others_only`: the untracked ones alone. None when git cannot list
    them."""
    which = ["--others"] if others_only else ["--cached", "--others"]
    args = ["ls-files", *which, "--exclude-standard", "--full-name", "-z", "--", *paths]
    return _paths(git(args, cwd, LIST_TIMEOUT_S))


def commits_ahead(root: str | None, commit: str, ref: str) -> int | None:
    """How many commits `ref` holds that `commit` does not; None when either is unknown to
    the checkout, or `commit` (the server's) is not 7 to 40 hex characters, which git could
    read as an option."""
    if not COMMIT.fullmatch(commit):
        return None
    count = git(["rev-list", "--count", f"{commit}..{ref}"], root)
    return int(count) if count and count.isdigit() else None


def _address(reference: str) -> str:
    """A remote URL or a repository reference as `without_user_info` reads it, without
    the remote-helper prefixes it starts with."""
    return HELPERS.sub("", without_user_info(reference), count=1)


def _unhosted(first: str) -> bool:
    """Whether `first`, the first part of a reduction, holds a `:` outside a host in
    brackets that it starts with. The reduction replaces the `:` that ends the host
    part, so one is left in the first part only where no host stands before that `:`,
    or where brackets follow other text. Read again, such a part is a host and a port,
    or a host and a path: with no identity for it, no `:` of the parts a reference has
    ends a host when they are read again."""
    rest = first[first.find("]") + 1 :] if first.startswith("[") else first
    return ":" in rest


def _identity_parts(reference: str) -> list[str]:
    """The parts of a remote URL or a repository reference that has a repository
    identity: read by `without_user_info`, lowercased, with the remote-helper prefixes
    it starts with, the scheme, the login of `login@host:path`, a port and `.git`
    dropped, and split at `/`. The prefixes name the program git hands the address to,
    and the address names the repository. A scheme is a name of letters, digits, `+`,
    `.` and `-` before `://` that starts with a letter, a digit or a `+`. A port stands
    after the host of a URL with a
    scheme, of a `host:port/path` written with none, and of a value with no scheme
    whose text before the `@` holds a `:`; in `login@host:path` the digits after the
    `:` are a part of the path, as git reads them. A `:` ends the host only before the
    first `/` that follows the host: one after that `/` stays in the owner or the name
    it stands in, and is read there again in the host and path a command sends. A URL
    that ends with its port has the host alone; with no scheme and no `/`,
    `host:digits` is a host and a path, as git reads it. A host written in brackets is
    one part, with the `:` it holds. The host part is read after its last `@`: a host holds
    no `@`, so what stands before it is a login. [] for a reference with no identity:
    a path on the machine (`LOCAL_PATH`), one with an empty host, one whose first part
    holds a `:` outside a host in brackets that it starts with (`_unhosted`), or one
    with an `@`, a
    `?` or a `#`, written or percent-encoded (`ESCAPED`), or a `\\` in any part, the
    first three or one past them. The folders of a path are no host, owner or name, and
    a `\\` stands between them where the reduction splits at `/` alone. The reader cuts
    a user info only where it knows its end, so the text before an `@` that is left can
    be a part of one, and a query or a fragment is no part of a repository's name. An
    escape inside a user info the reader cuts is dropped with it. The server holds the
    same rule (`identity_parts` in server/code/domain/index/remote.py)."""
    read = _address(reference)
    if LOCAL_PATH.match(read):
        return []
    # git hands a URL to the program its scheme names, whatever the name: a letter, a
    # digit or a `+`, then any of those, `.` and `-`.
    u, schemes = re.subn(r"^[a-z0-9+][a-z0-9+.-]*://", "", read, flags=re.I)
    login = re.match(r"[^@/]+@", u)
    if login:
        u = u[login.end() :]
    # `login@host:path` has no port number. A `:` before the `@` is a user info written
    # without its scheme, where a port can follow the host.
    portless = not schemes and login is not None and ":" not in login.group()
    host = BRACKETED.match(u)
    # The host ends at the first `/` after a host in brackets, or after the slashes the
    # value starts with. A `:` ends it only in that text: one after the `/` is a
    # character of the owner or the name it stands in, as git keeps it in the path.
    at = host.end() if host else len(u) - len(u.lstrip("/"))
    head, slash, tail = u[at:].partition("/")
    # A port ends that text, in a URL with a scheme or before the `/`. With neither,
    # the `:` stands between a host and a path, digits alone included.
    ported = not portless and bool(schemes or slash)
    head = re.sub(r":\d*\Z|:" if ported else r":", "/", head, count=1)
    u = u[:at] + head + slash + tail
    u = re.sub(r"\.git$", "", u.rstrip("/"), flags=re.I).rstrip("/").lower()
    parts = [p for p in u.split("/") if p]
    if parts:
        parts[0] = parts[0].rpartition("@")[2]
    if (
        not parts
        or not parts[0]
        or _unhosted(parts[0])
        or any(c in part for part in parts for c in "@?#\\")
        or any(ESCAPED.search(part) for part in parts)
    ):
        return []
    return parts


def canonical_remote(url: str) -> str:
    """`host/owner/name` of a remote URL or a host/owner/name reference, lowercased, with
    the scheme, user info (credentials included), port and `.git` dropped, as the server
    derives the id of a reference; '' for a reference that states no host, and for one
    with no repository identity (`_identity_parts`). The user info is cut first, as
    `without_user_info` cuts it, so no part of it is read as a host, an owner or a
    name."""
    parts = _identity_parts(url)
    return "/".join(parts[:3]) if len(parts) >= 3 else ""


def host_and_path(reference: str) -> str:
    """The host and path of a remote URL or a host/owner/name reference: every part of
    its reduction (`_identity_parts`) joined; '' for one that names no host, owner and
    name (`canonical_remote`). Every part, not the first three: the server derives the
    id from the first three and matches a name by the last two, so a repository whose
    path has more than two parts is found by either."""
    parts = _identity_parts(reference)
    return "/".join(parts) if len(parts) >= 3 else ""


@dataclass(frozen=True, slots=True)
class Checkout:
    """The checkout a command runs in."""

    root: str
    # The host and every part of the path of its origin (`repo_reference`), which a
    # `--repo` that names the checkout is compared with (`reads_checkout`); '' without
    # an origin that names a host, owner and name, and for an origin with no repository
    # identity.
    remote: str
    head_sha: str
    # HEAD's branch; 'HEAD' when detached.
    branch: str
    # Its origin as `origin_repo` reads it, which a command that reads the checkout
    # names it from (`checkout_sent`); '' without one.
    origin: str


def find(cwd: str | None = None) -> Checkout | None:
    """The checkout holding `cwd` (the current directory for None); None outside one, or
    in one with no commit yet."""
    root = toplevel(cwd)
    head = git(["rev-parse", "HEAD"], root) if root else None
    if root is None or not head:
        return None
    branch = git(["rev-parse", "--abbrev-ref", "HEAD"], root) or ""
    origin = origin_repo(root)
    return Checkout(root, host_and_path(origin), head, branch, origin)


def relative_path(checkout: Checkout, path: str, *, cwd: str | None = None) -> str:
    """`path`, given from `cwd` (the current directory for None) or absolute, as a path
    from the checkout's root with `/` between its parts; ValueError for one outside the
    checkout. The file need not exist: one deleted here still names its lines."""
    top = os.path.realpath(checkout.root)
    full = os.path.realpath(os.path.join(cwd or os.getcwd(), path))
    rel = os.path.relpath(full, top)
    if rel == os.pardir or rel.startswith(os.pardir + os.sep) or rel == os.curdir:
        raise ValueError(f"{path} is not a file of the checkout at {checkout.root}")
    return rel.replace(os.sep, "/")


def pushed_commit(checkout: Checkout) -> str:
    """The newest commit of HEAD's history that the remote's default branch holds: HEAD
    itself once it is pushed there, else where HEAD's branch left it; with no default
    branch known, where HEAD's history meets its upstream. '' when git names none."""
    return (
        branch_base(checkout.root, "refs/remotes/origin/HEAD", NEAR_TIMEOUT_S)
        or branch_base(checkout.root, "@{upstream}", NEAR_TIMEOUT_S)
        or ""
    )


def differs(checkout: Checkout, rel: str, commit: str) -> bool:
    """Whether the checkout's file `rel` differs from its copy in `commit`: uncommitted
    edits and commits since both count. False when git cannot tell, or `commit` is not 7 to
    40 hex characters."""
    if not COMMIT.fullmatch(commit):
        return False
    done = run_git(["diff", "--quiet", commit, "--", rel], checkout.root, NEAR_TIMEOUT_S)
    return done is not None and done[0] == 1


def reads_checkout(checkout: Checkout, repo: str, namespace: str | None) -> bool:
    """Whether a command's paths and commit come from `checkout`: `repo` names the
    checkout's origin, or neither `repo` nor `namespace` is given. A `repo` that names a
    host names the origin when both have one host and path (`host_and_path`,
    `Checkout.remote`): the same host and the same parts of the path, in the same
    number. One that names none, an owner/name, names it when it is the last two parts
    of the origin's path, unless its owner holds a `:`, which written alone reads as a
    host and a path. A code namespace, named by either, or another repository is
    read as outside a checkout: the server resolves its repository. So is a value
    `repo_reference` refuses (`unnamed`), whose reduction can be the origin's owner and
    name: the command ends with that refusal."""
    if not repo:
        return not namespace
    if not checkout.remote or unnamed(repo):
        return False
    named = host_and_path(repo)
    if named:
        return named == checkout.remote
    return owner_name(repo) == owner_name(checkout.remote)


# The two forms that state a host and that `repo_reference` takes. Every value it
# refuses is neither: a URL it refuses names no owner or holds one of the three
# characters, written or percent-encoded, after the host it is read with, a path on the
# machine names no host, and a reduction that holds a `\` names no host/owner/name.
HOSTED = (
    "host/owner/name with no @, ? or #, or a URL of a host, an owner and a name with no "
    "@, ? or # after the host"
)
# What `repo_reference` refuses the value of `{option}` with: the names that work, and
# none of the value.
NOT_NAMED = (
    "{option} names no repository: pass repo:<id>, a code namespace, an owner/name or " + HOSTED
)


def unnamed(repo: str) -> bool:
    """Whether `repo` names no `host/owner/name` (`canonical_remote`) and holds `://`,
    an `@`, a `?` or a `#`, written or percent-encoded (`ESCAPED`), or a `\\`, or is a
    path on the machine (`LOCAL_PATH`): `repo_reference` refuses such a value, and a
    command that finds no repository for one prints none of it. Its user info can be a
    credential, a query or a fragment is no part of a repository's name, an escape is
    its character in another spelling, and the folders of a path name no repository."""
    return not canonical_remote(repo) and (
        "://" in repo
        or any(c in repo for c in "@?#\\")
        or ESCAPED.search(repo) is not None
        or LOCAL_PATH.match(_address(repo)) is not None
    )


def repo_reference(repo: str, *, option: str = "--repo") -> str:
    """The repository the value of a command's `option` names: the host and path of a
    remote URL or a host/owner/name reference, every part of it (`host_and_path`), so
    read without the user info of a URL; else the value itself (an owner/name, a code
    namespace or a `repo:<id>`); '' for none. A checkout's remote is the same text
    (`Checkout.remote`). A command sends it where the server reads it as the value
    (`repo_sent`), and stores or compares it where nothing resolves it.
    ValueError(`NOT_NAMED`, which names `option`) for a value that is `unnamed`: a URL
    that names no repository, a path on the machine, and any value with an `@`, a `?`
    or a `#`, written or percent-encoded, or a `\\` that names none."""
    if unnamed(repo):
        raise ValueError(NOT_NAMED.format(option=option))
    return host_and_path(repo) or repo


def repo_sent(repo: str, *, option: str = "--repo") -> str:
    """What a command sends and prints for `repo`, the value of its `option` or a
    checkout's origin, where the server resolves the repository: what names the
    repository in it (`repo_reference`), the host and path of a remote or a
    host/owner/name, and a `repo:<id>`, a code namespace or another name as given. The
    server resolves the repository from the text it is sent alone, so that reduction
    goes only where the server reads in it the host/owner/name and the owner/name it
    reads in the value (`canonical_remote`, `owner_name`) and it holds no `:` after its
    host: the two builds that serve during an upgrade read a `:` there as two
    repositories (the rule "A remote names its host, owner and name whatever its scheme
    is called, and a `:` ends the host only before the first `/`" of
    docs/architecture/rolling-upgrades.md). Where the reduction holds one, or the
    server reads another repository in it (a name that ends in `.git` twice, after any
    number of path parts) or none (a name of `.git` alone, which it cuts), the value
    goes as read (`without_user_info`), and each build resolves the repository it
    reads in that value. ValueError(`NOT_NAMED`, which names `option`) for a value that
    names no repository (`unnamed`), and for one that would go as read and holds an
    `@`, since what stands before it can be a login."""
    named = repo_reference(repo, option=option)
    # The host of a reduction holds no `/`, in brackets or not.
    alike = ":" not in named.partition("/")[2]
    # The first three parts and the last two: a path of more than two parts has both.
    hosted = canonical_remote(named) == canonical_remote(repo)
    if alike and hosted and owner_name(named) == owner_name(repo):
        return named
    read = without_user_info(repo)
    if "@" in read:
        raise ValueError(NOT_NAMED.format(option=option))
    return read


# What a command that reads a checkout says when it sends nothing for its origin
# (`checkout_sent`): the two names that are read as outside the checkout, and none of
# the origin.
ORIGIN_NOT_SENT = (
    "this checkout's origin names no repository: pass --repo with repo:<id> or a code namespace"
)


def checkout_sent(checkout: Checkout) -> str:
    """What a command that reads `checkout` sends and prints for its repository: its
    origin by the rule of a `--repo` (`repo_sent`), never the `--repo` that names the
    checkout; '' without an origin that names a host, owner and name.
    ValueError(`ORIGIN_NOT_SENT`) for an origin nothing is sent for."""
    if not checkout.remote:
        return ""
    try:
        return repo_sent(checkout.origin)
    except ValueError:
        raise ValueError(ORIGIN_NOT_SENT) from None


def no_repository(checkout: Checkout | None) -> str:
    """What a command that reads one repository says when it names none and `checkout`,
    the checkout it runs in (None outside one), has no origin to take it from."""
    if checkout is None:
        return "pass --repo; this directory is not a checkout of a repository"
    return "pass --repo; this checkout has no origin that names a repository"


def owner_name(url: str) -> str:
    """`owner/name` of a remote URL or a repository name: the last two parts of its
    reduction (`_identity_parts`), so no login is read as a part of it, and a URL whose
    path has one part is named by its host and name; '' for one that names no owner and
    name, and for one with no repository identity."""
    parts = _identity_parts(url)
    return "/".join(parts[-2:]) if len(parts) >= 2 else ""


def file_in_checkout(target: str) -> tuple[str, str] | None:
    """(its path from the checkout root, the checkout's origin as `origin_repo` gives it)
    when `target` is a file of the checkout holding the current directory and that checkout
    has an origin; None otherwise."""
    if not os.path.isfile(target) or (root := toplevel()) is None:
        return None
    path = os.path.relpath(os.path.realpath(target), os.path.realpath(root))
    origin = origin_repo(root)
    if path == os.pardir or path.startswith(os.pardir + os.sep) or not origin:
        return None
    return path.replace(os.sep, "/"), origin


def checkout_verdict(
    *,
    local_sha: str,
    trunk_sha: str,
    marked: bool,
    contains_marking: bool | None,
    base_sha: str | None,
    cites_gone: str,
) -> Verdict:
    """What the checkout's copy of a section means for its mark: `equal` to trunk's text;
    `different` when unmarked or when git answered neither containment nor a merge base;
    marked and the branch changed it (`changes`, or `still_names` while it still cites a
    gone name); marked and it predates the commit that marked it (`predates`).
    `local_sha` is '' when the section is not in the checkout's file, `base_sha` '' when
    it was not at the merge base and None when no merge base was read, `contains_marking`
    None when unknown."""
    if local_sha and local_sha == trunk_sha:
        return "equal"
    if not marked or (contains_marking is None and base_sha is None):
        return "different"
    changed = contains_marking is True or (base_sha is not None and local_sha != base_sha)
    if not changed:
        return "predates"
    return "still_names" if cites_gone else "changes"


def is_ancestor(commit: str, root: str | None = None) -> bool | None:
    """Whether the checkout's HEAD holds `commit`; None when the checkout does not know the
    commit or git does not answer."""
    done = run_git(["merge-base", "--is-ancestor", commit, "HEAD"], root)
    return {0: True, 1: False}.get(done[0]) if done is not None else None


def merge_base(commit: str, known: bool | None, root: str | None = None) -> str | None:
    """The merge base of HEAD with `commit` when the checkout knows the commit (`known`,
    as is_ancestor answered), else with `origin/HEAD`; None when git reads none."""
    ref = commit if known is not None else "refs/remotes/origin/HEAD"
    return git(["merge-base", "HEAD", ref], root) or None


def show(base: str, path: str, root: str | None = None) -> str | None:
    """The file at `path` (from the checkout's root) in commit `base`; '' when the commit
    has no such file, None when git does not answer or the file is over
    LOCAL_FILE_MAX_BYTES, which the file hook's git read does not hold either."""
    done = run_git(["show", f"{base}:{path}"], root)
    if done is None or len(done[1]) > LOCAL_FILE_MAX_BYTES:
        return None
    return done[1].decode("utf-8", errors="replace") if done[0] == 0 else ""


class FileCopy:
    """A file's text, split into its hashed sections once."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.sections = hashed_sections(text)

    def section(self, section_path: Sequence[str], ordinal: int) -> tuple[str, str] | None:
        """(text hash, text) of the section at heading path `section_path` (the preamble
        for none), the `ordinal`-th of that path: its body, or for a heading whose own
        body is empty its subtree. None when the file has no such section."""
        sections, want = self.sections, tuple(section_path)
        for i, s in enumerate(sections):
            if s.path != want or s.ordinal != ordinal:
                continue
            end = s.end
            if s.subtree_sha256:
                later = (j for j in range(i + 1, len(sections)) if sections[j].depth <= s.depth)
                end = next((sections[j - 1].end for j in later), len(self.text))
            return text_sha256(s), self.text[s.start : end]
        return None


def local_text(root: str, path: str) -> str | None:
    """The checkout's file at `path` (from its root); None when it is not read: missing,
    outside the checkout, not a file, over LOCAL_FILE_MAX_BYTES or unreadable."""
    top = os.path.realpath(root)
    target = os.path.realpath(os.path.join(top, path))
    if not target.startswith(top + os.sep):
        return None
    try:
        if os.path.getsize(target) > LOCAL_FILE_MAX_BYTES:
            return None
        with open(target, encoding="utf-8", errors="replace", newline="") as f:
            return f.read()
    except OSError:
        return None


def cited_name(text: str, names: Sequence[str]) -> str:
    """The first of `names` that `text` cites as a word, '' for none: a superset of the
    server's citation rule, so an uncertain case still names the name."""
    for name in names:
        if name and re.search(rf"(?<![\w.:]){re.escape(name)}(?!\w)", text):
            return name
    return ""


class CheckoutCopies:
    """The comparisons of one command in the checkout at `root`: each git read, and each
    file read and split, once."""

    def __init__(self, root: str) -> None:
        self.root = root
        self._known: dict[str, bool | None] = {}
        self._bases: dict[str, str | None] = {}
        self._files: dict[tuple[str, str], FileCopy | None] = {}

    def verdict(
        self,
        path: str,
        section_path: Sequence[str],
        ordinal: int,
        *,
        trunk_sha: str,
        commit: str,
        gone_names: Sequence[str],
    ) -> Verdict | None:
        """The verdict of the section at `section_path`/`ordinal` of the checkout's file
        `path`, whose text hash on trunk is `trunk_sha`, marked by `commit` (unmarked when
        it is not a hex sha) with `gone_names` gone on trunk; None when the file is not
        read, which compares nothing. Git is asked only for a marked copy that differs
        from trunk's."""
        local = self._file("", path, lambda: local_text(self.root, path))
        if local is None:
            return None
        found = local.section(section_path, ordinal)
        local_sha = found[0] if found else ""
        marked = COMMIT.fullmatch(commit) is not None
        contains = base_sha = None
        if marked and not (local_sha and local_sha == trunk_sha):
            if commit not in self._known:
                self._known[commit] = is_ancestor(commit, self.root)
            contains = self._known[commit]
            if contains is not True:
                base_sha = self._base_sha(commit, contains, path, section_path, ordinal)
        return checkout_verdict(
            local_sha=local_sha,
            trunk_sha=trunk_sha,
            marked=marked,
            contains_marking=contains,
            base_sha=base_sha,
            cites_gone=cited_name(found[1], gone_names) if found else "",
        )

    def _base_sha(
        self,
        commit: str,
        contains: bool | None,
        path: str,
        section_path: Sequence[str],
        ordinal: int,
    ) -> str | None:
        """The section's text hash at the merge base: '' when it was not there, None when
        no merge base or file was read."""
        key = commit if contains is not None else ""
        if key not in self._bases:
            self._bases[key] = merge_base(commit, contains, self.root)
        base = self._bases[key]
        if base is None:
            return None
        copy = self._file(base, path, lambda: show(base, path, self.root))
        if copy is None:
            return None
        found = copy.section(section_path, ordinal)
        return found[0] if found else ""

    def _file(self, at: str, path: str, read: Callable[[], str | None]) -> FileCopy | None:
        """The file at `path` in commit `at` ('' for the checkout's own copy), read with
        `read` and split once; None when it was not read."""
        if (at, path) not in self._files:
            text = read()
            self._files[at, path] = None if text is None else FileCopy(text)
        return self._files[at, path]
