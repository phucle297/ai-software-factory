"""One git worktree per run. The operator's checkout is read once and never written."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile

from .process import LaunchError, run as execute
from .security import has_secrets, is_manifest, printable, redact, tail

SETUP_TIMEOUT = 3600
SCRATCH = ("final", "check")  # Run ids contain no dot, so the suffix cannot name another run.
PATCH_SCAN = 32 << 20
_CONFIG = ("core.hooksPath=/dev/null", "core.fsmonitor=false", "core.sparseCheckout=false",
           "core.safecrlf=false", "core.trustctime=true", "core.untrackedCache=false",
           "worktree.useRelativePaths=false")

# Python can write bytecode caches despite PYTHONDONTWRITEBYTECODE. Untracked ones never count.
UNTRACKED = ("--others", "--exclude=__pycache__/", "--exclude-standard")


def repository(project):
    """Nearest folder holding .git. Finding it by path keeps git errors from looking like no repository."""
    for folder in (project, *project.parents):
        if os.path.lexists(folder / ".git"):
            return folder
    return None


def summarize(paths, limit=10):
    shown = ", ".join(map(printable, paths[:limit]))
    return shown + (f" and {len(paths) - limit} more" if len(paths) > limit else "")


class Git:
    """Plumbing calls with hooks disabled and, for a worktree, a pinned git directory and private index."""

    def __init__(self, root, gitdir=None, index=None):
        self.root = Path(root)
        keep = ("PATH", "HOME", "XDG_CONFIG_HOME", "TMPDIR")
        self.env = {k: os.environ[k] for k in keep if k in os.environ}
        self.env.update(LC_ALL="C", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
        if gitdir:
            self.env.update(GIT_DIR=str(gitdir), GIT_WORK_TREE=str(root))
        if index:
            self.env["GIT_INDEX_FILE"] = str(index)

    def __call__(self, *args, data=b"", ok=(0,), out=subprocess.PIPE, env=None):
        command = ["git"]
        for item in _CONFIG:
            command += ["-c", item]
        result = subprocess.run([*command, *args], cwd=self.root, env={**self.env, **(env or {})},
                                input=data, stdout=out, stderr=subprocess.PIPE, start_new_session=True)
        if result.returncode not in ok:
            detail = tail(redact(result.stderr.decode("utf-8", "replace")), 500).strip()
            raise ValueError(f"git {args[0]} failed: {detail}")
        return result.stdout

    def text(self, *args, **options):
        return os.fsdecode(self(*args, **options)).strip()

    def names(self, *args):
        return [os.fsdecode(name) for name in self(*args).split(b"\0") if name]


def base_commit(project):
    """Validate the checkout a run starts from and return its HEAD commit."""
    root = repository(project)
    if root != project:
        raise ValueError(f"--project must be the root of its git repository: {root}")
    git = Git(project)
    dirty = [entry[3:] for entry in git.names("status", "--porcelain", "-z", "--no-renames",
                                              "--untracked-files=all")]
    if dirty:
        raise ValueError("the checkout has uncommitted changes. Commit, stash or ignore them first: "
                         + summarize(dirty))
    if not git.text("rev-parse", "-q", "--verify", "HEAD", ok=(0, 1)):
        raise ValueError("the git project has no commit to start from")
    return git.text("rev-parse", "HEAD")


def _delete(path):
    """Remove a directory tree, including folders that a gate or setup made read-only."""
    if path.is_symlink() or not path.exists():
        return
    path.chmod(0o700)
    for folder, names, _ in os.walk(path):
        for name in names:
            if not os.path.islink(os.path.join(folder, name)):
                os.chmod(os.path.join(folder, name), 0o700)
    shutil.rmtree(path)


def plan_worktree(home, run_id, base):
    return {"path": str(home / "worktrees" / run_id), "branch": f"aisf/{run_id}", "base": base,
            "gitdir": None, "tree": None, "restore": None, "ready": False, "setup_done": False,
            "preflight_done": False}


class Workspace:
    def __init__(self, state, folder, env=None):
        self.env = dict(env or {})  # For setup commands.
        self.state, self.folder, self.info = state, folder, state["worktree"]
        self.root = Path(self.info["path"])
        self.ref = "refs/heads/" + self.info["branch"]
        self.source = Git(state["project"])
        self.git = None

    # Creation and recovery

    def prepare(self, save, cancel=None):
        """Create or validate the worktree, then run setup once. Safe to call again after any stop."""
        info = self.info
        for name in SCRATCH:
            self.scratch(name).discard()  # Left by a process that was killed.
        if not info["ready"]:
            self._discard_unused()
            self._create()
            info["tree"] = None
        elif not os.path.lexists(self.root):
            self._create()
            info["setup_done"] = False
        self._open()
        if info["tree"] is None:
            tree = self.checkpoint()
            changed = self.changes(self._tree(info["base"]), tree)
            if changed:
                raise ValueError("a fresh worktree differs from HEAD, check line ending or filter "
                                 "settings for: " + summarize([p for _, p in changed]))
        elif not info["setup_done"]:
            # The directory can be new again or hold a partial setup. Return to the recorded edits.
            self.restore(info["tree"])
        info["ready"] = True
        save()
        if not info["setup_done"]:
            self._setup(cancel)
            info["setup_done"] = True
            save()

    def _discard_unused(self):
        """Remove a half-created worktree. No setup or task has used it yet."""
        if os.path.lexists(self.root):
            self.source("worktree", "remove", "--force", "--force", str(self.root), ok=(0, 128))
        if self.root.is_symlink():
            raise ValueError(f"{self.root} is a link, not the worktree of this run")
        if self.root.exists():
            shutil.rmtree(self.root)

    def _head(self):
        return self.source.text("rev-parse", "-q", "--verify", self.ref, ok=(0, 1))

    def _create(self):
        self.root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        head = self._head()
        # Two force flags also replace a registration whose directory is gone or was never finished.
        target = [str(self.root), self.info["branch"]] if head else [
            "-b", self.info["branch"], str(self.root), self.info["base"]]
        self.source("worktree", "add", "-q", "--force", "--force", *target)
        self.info["gitdir"] = Git(self.root).text("rev-parse", "--absolute-git-dir")

    def _open(self):
        gitdir = Path(self.info["gitdir"])
        problem = f"{self.root} is not the worktree of this run"
        try:
            if (not stat.S_ISDIR(os.lstat(self.root).st_mode)
                    or not stat.S_ISREG(os.lstat(self.root / ".git").st_mode)
                    or os.fsencode((self.root / ".git").read_text().strip()) != b"gitdir: " + os.fsencode(gitdir)
                    or (gitdir / "gitdir").read_text().strip() != str(self.root / ".git")
                    or (gitdir / "HEAD").read_text().strip() != "ref: " + self.ref):
                raise ValueError(problem)
        except OSError:
            raise ValueError(problem) from None
        head = self._head()
        if head != self.info["base"] and not self._delivered(head):
            raise ValueError(f"branch {self.info['branch']} moved outside this run. "
                             f"Reset it to {self.info['base']} before resuming")
        # Rebuild the private index. A stopped process can leave it locked or incomplete.
        index = self.folder / "index"
        for path in (index, self.folder / "index.lock"):
            path.unlink(missing_ok=True)
        self.git = Git(self.root, gitdir, index)
        self.git("read-tree", self.info["base"])

    def _setup(self, cancel):
        before = self.checkpoint()
        try:
            for argv in self.state["setup"]:
                output = {"stdout": b"", "stderr": b""}

                def consume(key, data):
                    output[key] = (output[key] + data)[-65536:]

                try:
                    code = execute(argv, cwd=self.root, timeout=SETUP_TIMEOUT, cancel=cancel,
                                   consume=consume, limit=64 << 20, env=self.env)
                except LaunchError as error:
                    raise ValueError(f"setup {argv[0]}: {error}. Check gate_env in harness.json") from None
                if code:
                    detail = redact((output["stdout"] + output["stderr"]).decode("utf-8", "replace"))
                    raise ValueError(f"setup command {argv[0]} exited with status {code}\n{tail(detail, 4096)}")
            changed = self.changes(before, self.checkpoint())
            if changed:
                raise ValueError("setup changed project files: " + summarize([p for _, p in changed])
                                 + ". Use a command that keeps lockfiles, or ignore generated files")
        except ValueError:
            self.restore(before)
            raise

    def scratch(self, name):
        return Scratch(self, name)

    # Tree snapshots, stored as unreferenced git objects

    def _tree(self, commit):
        return self.source.text("rev-parse", commit + "^{tree}")

    def base_tree(self):
        return self._tree(self.info["base"])

    def _nested(self):
        return [p for p in self.git.names("ls-files", "-z", *UNTRACKED)
                if p.endswith("/")]

    def checkpoint(self):
        """Record every tracked and unignored file. Return the git tree id."""
        nested = self._nested()
        if nested:
            raise ValueError("nested git repositories are not supported: " + summarize(nested))
        self.git("add", "--update", ".")
        self.git("add", "--all", ".", ":(exclude,glob)**/__pycache__/**")
        self.info["tree"] = self.git.text("write-tree")
        return self.info["tree"]

    def ignores(self, path):
        return "__pycache__" in Path(path).parts or bool(self.git(
            "check-ignore", "-z", "--stdin", ok=(0, 1), data=b"./" + os.fsencode(path) + b"\0"))

    def changes(self, before, after):
        """List (status, path) pairs. Status is A, M, D or T."""
        fields = self.git.names("diff-tree", "-r", "-z", "--no-renames", "--name-status", before, after)
        return list(zip(fields[::2], fields[1::2]))

    def restore(self, tree):
        """Put files back to a recorded tree. Ignored files stay. Return the tree that was replaced."""
        if self.git.text("cat-file", "-t", tree, ok=(0, 128)) != "tree":
            raise ValueError("the saved worktree contents are no longer in the repository. Start a new run")
        for path in self._nested():
            shutil.rmtree(self.root / path)
        current = self.checkpoint()
        if current != tree:
            self.git("read-tree", "--reset", "-u", tree)
            if self.checkpoint() != tree:
                raise ValueError("could not restore the worktree")
        return current

    def reclaim(self):
        """Undo changes an agent made to this worktree's own git metadata. Return True if there were any."""
        link, gitdir = self.root / ".git", Path(self.info["gitdir"])
        pointer = b"gitdir: " + os.fsencode(gitdir)
        damaged = False
        if link.is_symlink() or not link.is_file() or link.read_bytes().strip() != pointer:
            if link.is_dir() and not link.is_symlink():
                shutil.rmtree(link)
            else:
                link.unlink(missing_ok=True)
            link.write_bytes(pointer + b"\n")
            damaged = True
        if ((gitdir / "HEAD").read_text().strip() != "ref: " + self.ref
                or self._head() != self.info["base"]):
            self.source("update-ref", self.ref, self.info["base"])
            self.git("symbolic-ref", "HEAD", self.ref)
            damaged = True
        return damaged

    # Delivery

    def review(self):
        """Return the cumulative change to approve and its raw paths. The change is None when empty."""
        base, tree = self.info["base"], self.checkpoint()
        changed = self.changes(self._tree(base), tree)
        if not changed:
            return None, []
        patch = self.folder / "final.diff"
        with tempfile.NamedTemporaryFile(dir=self.folder, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                self.git("diff-tree", "-p", "--binary", "--full-index", "--no-renames", "--no-ext-diff",
                         "--no-textconv", "--no-color", self._tree(base), tree, out=stream)
                with temporary.open("rb") as source:
                    digest = hashlib.sha256()
                    while block := source.read(1 << 20):
                        digest.update(block)
                temporary.replace(patch)
            finally:
                temporary.unlink(missing_ok=True)
        binding = [self.state["id"], self.state["project"], self.info["branch"], base, tree, digest.hexdigest()]
        with patch.open("rb") as source:  # Native agents write files without the broker's check.
            suspicious = has_secrets(source.read(PATCH_SCAN).decode("utf-8", "replace"))
        final = {"id": hashlib.sha256(json.dumps(binding).encode()).hexdigest(),
                "base": base, "tree": tree, "diff": str(patch), "diff_sha256": digest.hexdigest(),
                "possible_credentials": suspicious,
                "files": [{"status": s, "path": printable(p)} for s, p in changed],
                "dependency_changes": [printable(p) for _, p in changed if is_manifest(p)],
                "deletions": [printable(p) for s, p in changed if s == "D"]}
        return final, [p for _, p in changed]

    def _delivered(self, head):
        final = self.state.get("final") or {}
        return bool(head and final.get("approved")
                    and self.source.text("rev-parse", head + "^@") == self.info["base"]
                    and self._tree(head) == final["tree"])

    def commit(self, final):
        """Commit the approved tree to the run branch. Adopt a commit left by an interrupted call."""
        head = self._head()
        if head == self.info["base"]:
            message = f"aisf: {self.state['goal'].strip().splitlines()[0][:72]}\n\nRun: {self.state['id']}\n"
            env = {}
            if not self.source.text("config", "user.email", ok=(0, 1)):
                for who in ("AUTHOR", "COMMITTER"):
                    env.update({f"GIT_{who}_NAME": "AISF harness", f"GIT_{who}_EMAIL": "aisf@localhost"})
            head = self.git.text("commit-tree", final["tree"], "-p", self.info["base"], "-F", "-",
                                 data=message.encode("utf-8", "replace"), env=env)
            self.git("update-ref", self.ref, head, self.info["base"])
        elif not self._delivered(head):
            raise ValueError(f"branch {self.info['branch']} moved outside this run")
        visible = Git(self.root, self.info["gitdir"])
        visible("read-tree", final["tree"])
        visible("update-index", "-q", "--refresh", ok=(0, 1))
        return head


class Scratch(Workspace):
    """A temporary detached worktree. It never holds edits that anyone needs."""

    def __init__(self, owner, name):
        self.state, self.env, self.source = owner.state, owner.env, owner.source
        self.root = owner.root.with_name(f"{owner.root.name}.{name}")
        self.index = owner.folder / f"{name}-index"
        self.info = {"tree": None}
        self.git = None

    def open(self, tree, cancel=None):
        """Check out exactly this tree on top of the base commit and run setup in it."""
        self.discard()
        base = self.state["worktree"]["base"]
        self.source("worktree", "add", "-q", "--detach", str(self.root), base)
        self.git = Git(self.root, Git(self.root).text("rev-parse", "--absolute-git-dir"), self.index)
        self.git("read-tree", base)
        self.restore(tree)
        self._setup(cancel)

    def discard(self):
        _delete(self.root)
        self.source("worktree", "remove", "--force", "--force", str(self.root), ok=(0, 128))
        for path in (self.index, self.index.with_name(self.index.name + ".lock")):
            path.unlink(missing_ok=True)
