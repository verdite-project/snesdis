"""link.py -- the toolkit in a game's repository: the git submodule toolkit/, pinned to one commit.

    python tools/kit.py verify              in a game: is toolkit/ the pinned commit, unmodified?
    python tools/kit.py sync [WHAT]         in a game: pin another commit, and write the thin commands of that commit
    python tools/kit.py commands            in a game: only write the thin commands
    python -m snesdis kit link GAME         in a checkout of the toolkit: link GAME to the commit checked out here

WHAT is a commit, tag or branch on GitHub (default: main), or the folder of a checkout, whose commit is taken from
there. `sync` and `link` stage what they change and commit nothing. A commit that is not on GitHub can be pinned to try it, with a
warning: nobody else can fetch it.

`link` also turns a game that holds a copy of the package in tools/snesdis/ into a linked one: it removes the copy
and its version file, changes `tools/snesdis/` to `toolkit/snesdis/` in the tracked files (not in CLAUDE.md), and lists the
lines left for you. It wants a game without uncommitted changes and with an unmodified copy.

The commands in tools/ and the game's own scripts import `snesdis` through tools/snesdis.py, which says where the package is.
A change is made in the toolkit's repository, not in toolkit/; to try one in a game, set SNESDIS_TOOLKIT to
the folder of your checkout. `verify` fails then, because the tools that run are not the pinned ones.
"""
import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys

from snesdis import cli

URL = "https://github.com/verdite-project/snesdis.git"
NAME = "toolkit"
SKIP = ("__pycache__",)
OLD = (("tools/snesdis/tests -t tools", "toolkit/snesdis/tests -t toolkit"), ("tools/snesdis/", "toolkit/snesdis/"))
LEFT = r"tools/snesdis(/|\.version)|cop(y|ies) of (the|a|this) (toolkit|package)|top_level_dir="


def tree(package):
    """{path in the package: SHA-1 of its text with \\n line ends}"""
    out = {}
    for top, dirs, files in os.walk(package):
        dirs[:] = sorted(d for d in dirs if d not in SKIP)
        for fn in sorted(files):
            if fn.endswith(".pyc"):
                continue
            p = os.path.join(top, fn)
            with open(p, "rb") as f:
                out[os.path.relpath(p, package).replace("\\", "/")] = hashlib.sha1(f.read().replace(b"\r\n", b"\n")).hexdigest()
    return out


# ------------------------------------------------------------------------------------ git
def git(folder, *args, ok=False):
    """The output of a git command in `folder`; None when it fails and `ok` allows that."""
    try:
        r = subprocess.run(["git", "-C", folder, *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except OSError:
        raise SystemExit("git is not installed, or not on PATH")
    if r.returncode:
        if ok:
            return None
        raise SystemExit("git %s in %s: %s" % (" ".join(args), folder, r.stderr.strip()))
    return r.stdout.strip()


def is_top(folder):
    """True when `folder` is the top of a git checkout of its own."""
    return os.path.isdir(folder) and git(folder, "rev-parse", "--show-prefix", ok=True) == ""


def commit_of(folder):
    """The commit of a toolkit checkout without uncommitted changes."""
    if not os.path.isfile(os.path.join(folder, "snesdis", "kit", "link.py")):
        raise SystemExit("%s is not a toolkit checkout that games can link (no snesdis/kit/link.py)" % folder)
    if not is_top(folder):
        raise SystemExit("%s is not a git checkout: a game is linked to a commit, so clone the toolkit with git" % folder)
    if git(folder, "status", "--porcelain"):
        raise SystemExit("%s has uncommitted changes: commit them first" % folder)
    return git(folder, "rev-parse", "HEAD")


def pinned(game):
    """The commit that the game's repository names for toolkit/ (what is staged counts), or None."""
    t = (git(game, "ls-files", "-s", "--", NAME, ok=True) or "").split()
    return t[1] if t[:1] == ["160000"] else None


def warn_unpublished(toolkit, commit):
    url = git(toolkit, "remote", "get-url", "origin")
    if git(toolkit, "fetch", "-q", "origin", ok=True) is None:
        print("%s was not reached: make sure that commit %s is there before you push the game" % (url, commit[:12]))
    elif not git(toolkit, "branch", "-r", "--contains", commit, ok=True):
        print("commit %s is not on a branch of %s: nobody else can fetch it. Pin one that is before you push the game:\n"
              "  python tools/kit.py sync" % (commit[:12], url))


# ------------------------------------------------------------------------------------ the commands
def verify(game):
    """[problem]"""
    bad = []
    if os.environ.get("SNESDIS_TOOLKIT"):
        bad.append("SNESDIS_TOOLKIT is set: the tools that run are those in %s" % cli.PARENT)
    toolkit = os.path.join(game, NAME)
    pin = pinned(game)
    if not is_top(game):
        bad.append("%s is not the top of a git checkout: nothing says which commit of the toolkit belongs to it" % game)
    elif not pin:
        bad.append("toolkit/ is not a submodule of this repository (python -m snesdis kit link GAME makes it one)")
    elif git(game, "config", "-f", ".gitmodules", "submodule.%s.url" % NAME, ok=True) is None:
        bad.append(".gitmodules has no address for toolkit/: a clone could not fetch it")
    if not is_top(toolkit):
        bad.append("toolkit/ is not a git checkout: git submodule update --init")
    else:
        head = git(toolkit, "rev-parse", "HEAD")
        if pin and head != pin:
            bad.append("toolkit/ is at commit %s, this repository pins %s: git submodule update (or, to pin what is there: "
                       "python tools/kit.py sync %s)" % (head[:12], pin[:12], head[:12]))
        bad += ["edited:  toolkit: " + line for line in git(toolkit, "status", "--porcelain").splitlines()]
    for p, text in sorted(cli.wrappers().items()):
        try:
            with open(os.path.join(game, "tools", *p.split("/")), encoding="utf-8") as f:
                same = f.read() == text
        except OSError:
            bad.append("missing: tools/%s (python tools/kit.py commands)" % p)
            continue
        if not same:
            bad.append("differs: tools/%s, a thin command (python tools/kit.py commands)" % p)
    return bad


def write_commands(game):
    """Write and stage the thin commands of this package."""
    for p, text in cli.wrappers().items():
        to = os.path.join(game, "tools", *p.split("/"))
        os.makedirs(os.path.dirname(to), exist_ok=True)
        with open(to, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    git(game, "add", "--", *("tools/" + p for p in cli.wrappers()))


def add_submodule(game, commit, url):
    """toolkit/ at `commit`, taken from this checkout: that needs no network, and the commit may be unpublished."""
    toolkit = os.path.join(game, NAME)
    git(game, "init", "-q", NAME)
    git(toolkit, "remote", "add", "origin", url)
    git(toolkit, "fetch", "-q", "--no-tags", "--update-shallow", cli.PARENT, "HEAD")
    git(toolkit, "checkout", "-q", "--detach", commit)
    git(game, "submodule", "add", "--name", NAME, url, NAME)
    git(game, "submodule", "absorbgitdirs", NAME, ok=True)
    warn_unpublished(toolkit, commit)


def link(game, url=URL):
    """Link a game to the commit of this checkout. A copy of the package in tools/ goes."""
    game = os.path.abspath(game)
    commit = commit_of(cli.PARENT)
    copy = os.path.join(game, "tools", "snesdis")
    if not os.path.isfile(os.path.join(game, "game.toml")):
        raise SystemExit("%s has no game.toml: not a game" % game)
    if not is_top(game):
        raise SystemExit("%s is not the top of a git checkout (git init)" % game)
    if pinned(game):
        raise SystemExit("this game is linked already; python tools/kit.py sync pins another commit")
    if os.path.isdir(os.path.join(game, NAME)) and os.listdir(os.path.join(game, NAME)):
        raise SystemExit("%s exists and is not empty" % os.path.join(game, NAME))
    if git(game, "status", "--porcelain", "--untracked-files=no"):
        raise SystemExit("%s has uncommitted changes: commit them first, so that this change stands alone" % game)
    was_copy = os.path.isfile(os.path.join(copy, "cli.py"))
    if was_copy:
        r = subprocess.run([sys.executable, os.path.join(game, "tools", "kit.py"), "verify"], capture_output=True, text=True)
        if r.returncode:
            raise SystemExit("the copy in tools/snesdis/ is not what its version file says; not touched\n" + r.stdout + r.stderr)
    add_submodule(game, commit, url)
    if was_copy:
        git(game, "rm", "-r", "-q", "--", "tools/snesdis", "tools/snesdis.version")
        shutil.rmtree(copy, ignore_errors=True)             # __pycache__
    write_commands(game)
    print("toolkit/: linked to commit %s of %s" % (commit[:12], url), flush=True)
    if was_copy:
        rename(game)


def rename(game):
    """The new place of the package in the game's files, and a list of the lines that need a person."""
    files = [p for p in (git(game, "grep", "-I", "-l", "-z", "-F", OLD[1][0], "--", ".", ":!CLAUDE.md", ok=True) or "").split("\0") if p]
    for p in files:
        with open(os.path.join(game, *p.split("/")), "rb") as f:
            text = f.read()
        for a, b in OLD:
            text = text.replace(a.encode(), b.encode())
        with open(os.path.join(game, *p.split("/")), "wb") as f:
            f.write(text)
    if files:
        git(game, "add", "--", *files)
    print("tools/snesdis/ is now toolkit/snesdis/ in %d files. All of it is staged, nothing is committed." % len(files))
    left = [line for line in (git(game, "grep", "-I", "-n", "-E", LEFT, ok=True) or "").splitlines() if len(re.split(r":\d+:", line, maxsplit=1)[-1]) < 1000]
    print("Look at these lines, and say in the README that a clone needs --recursive:\n  " + "\n  ".join(left or ["(none)"]))


def sync(game, what):
    toolkit = os.path.join(game, NAME)
    if not pinned(game) or not is_top(toolkit):
        raise SystemExit("toolkit/ is not a submodule that is checked out here")
    if git(toolkit, "status", "--porcelain"):
        raise SystemExit("toolkit/ has uncommitted changes: they belong in a checkout of the toolkit's own repository; not touched")
    if os.path.isdir(what):
        commit = commit_of(os.path.abspath(what))
        git(toolkit, "fetch", "-q", "--no-tags", "--update-shallow", os.path.abspath(what), "HEAD")
    else:
        git(toolkit, "fetch", "-q", "--tags", "origin", ok=True)          # without a network: what is here already
        for ref in ("refs/remotes/origin/" + what, what):
            commit = git(toolkit, "rev-parse", "-q", "--verify", ref + "^{commit}", ok=True)
            if commit:
                break
        else:
            raise SystemExit("no commit, tag or branch %s in %s" % (what, git(toolkit, "remote", "get-url", "origin")))
    if git(toolkit, "cat-file", "-e", commit + ":snesdis/kit/link.py", ok=True) is None:
        raise SystemExit("commit %s is older than linked games: it cannot be pinned" % commit[:12])
    git(toolkit, "checkout", "-q", "--detach", commit)
    git(game, "add", "--", NAME)
    print("toolkit/: commit %s, staged with its thin commands" % commit[:12], flush=True)
    warn_unpublished(toolkit, commit)
    # that commit's own list of commands
    return subprocess.call([sys.executable, os.path.join(toolkit, "snesdis"), "kit", "commands"], env={**os.environ, "SNESDIS_GAME": game})


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=("verify", "sync", "commands", "link"))
    ap.add_argument("target", nargs="?", help="sync: a commit, tag, branch or checkout (default: main); link: the game")
    ap.add_argument("--url", default=URL, help="link: where clones of the game fetch the toolkit (default: %(default)s)")
    a = ap.parse_args(argv)
    if a.what == "link":
        if not a.target:
            ap.error("link needs the folder of a game")
        link(a.target, a.url)
        return 0
    game = cli.game()
    if not game:
        raise SystemExit("this is the toolkit alone: run python tools/kit.py %s in a game" % a.what)
    if a.what == "sync":
        return sync(game, a.target or "main")
    if a.what == "commands":
        write_commands(game)
        return 0
    bad = verify(game)
    for b in bad:
        print(b)
    if bad:
        print("kit verify: %d problem(s)" % len(bad))
        return 1
    print("kit verify: toolkit/ is the pinned commit %s, unmodified" % pinned(game)[:12])
    return 0
