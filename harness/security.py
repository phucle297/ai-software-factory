"""Project-relative file tools and the approval boundary for trusted extensions."""

import contextlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import unicodedata

from .ports import ApprovalRequired

_LIMIT = 1 << 20
_CREDENTIAL = re.compile(r"token|secret|password|passwd|api[_-]?key|private_key|credential", re.I)
_SECRET = re.compile(
    r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----|"
    r"\b(?:sk-[\w-]{16,}|gh[pousr]_\w{20,}|github_pat_\w{20,}|AKIA[A-Z0-9]{16})\b|"
    r"\bBearer\s+[a-z0-9._~+/=-]{8,}|"
    r"(?:api[_-]?key|token|secret|password|passwd|authorization)['\"]?\s*[:=]\s*['\"]?[^\s,'\";}\\]+",
    re.I,
)
_PRIVATE = re.compile(
    r"\.git|\.hg|\.svn|\.ssh|\.aws|\.gnupg|\.config|\.netrc|\.npmrc|\.pypirc|"
    r"\.env(?:\..*)?|id_(?:rsa|ed25519|ecdsa)|credentials(?:\..*)?|.*\.(?:pem|key|p12|pfx)",
    re.I,
)
_MANIFEST = re.compile(
    r"package(?:-lock)?\.json|npm-shrinkwrap\.json|yarn\.lock|pnpm-lock\.yaml|bun\.lockb?|"
    r"pyproject\.toml|poetry\.lock|uv\.lock|requirements.*\.txt|cargo\.(?:toml|lock)|"
    r"go\.(?:mod|sum)|gemfile(?:\.lock)?|composer\.(?:json|lock)|Pipfile(?:\.lock)?",
    re.I,
)


def check_secrets(value):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, allow_nan=False)
    # Match assignments embedded in JSON strings as well as top-level fields.
    if (_SECRET.search(text.replace(r'\"', '"')) or any(
            len(v) >= 8 and _CREDENTIAL.search(k) and v in text for k, v in os.environ.items())):
        raise ValueError("possible credential exposure")


_KEY_BLOCK = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)|"
    r"\A(?:(?!-----BEGIN ).)*?-----END [A-Z ]*PRIVATE KEY-----", re.S)
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_MASK = "[REDACTED]"


def redact(text):
    """Return text that check_secrets accepts. Never raise on a detected secret."""
    text = _KEY_BLOCK.sub(_MASK, _ANSI.sub("", text))
    for value in sorted((v for k, v in os.environ.items() if len(v) >= 8 and _CREDENTIAL.search(k)),
                        key=len, reverse=True):
        text = text.replace(value, _MASK)
    text = _SECRET.sub(_MASK, text)
    try:
        check_secrets(text)
        check_secrets([text])  # Its serialized form crosses the runtime boundary.
    except ValueError:
        return "[REDACTED: output withheld]"
    return text


def tail(text, limit):
    """Keep the last limit bytes without splitting a character."""
    data = text.encode("utf-8", "replace")
    return data[len(data) - limit:].decode("utf-8", "ignore") if len(data) > limit else text


def printable(path):
    """Show any filename as valid UTF-8 text."""
    return os.fsencode(path).decode("utf-8", "backslashreplace")


def is_manifest(path):
    return bool(_MANIFEST.fullmatch(Path(path).name))


def _path(value):
    if (not isinstance(value, str) or "\\" in value or "\0" in value
            or any(part in ("", ".", "..") for part in value.split("/"))):
        raise ValueError("expected a project-relative path")
    path = Path(value)
    for part in path.parts:
        if _PRIVATE.fullmatch(part) and part not in (".env.example", ".env.sample", ".env.template"):
            raise ValueError("protected path")
    return path


def _fold(path):
    # Protection must hold on file systems that ignore case or Unicode form.
    return Path(unicodedata.normalize("NFC", str(path)).casefold())


def is_protected(task, path):
    return any(p == "." or _fold(path).is_relative_to(_fold(p)) for p in task.get("protected_paths", []))


def check_scope(task, value, *, write=False):
    """Return the path if this task may use it. "." grants the whole project."""
    path = _path(value)
    roots = task.get("paths")
    if not isinstance(roots, list) or not any(p == "." or path.is_relative_to(_path(p)) for p in roots):
        raise ValueError("file outside task scope")
    if write and is_protected(task, path):
        raise ValueError(f"change to protected path {printable(path)}")
    return path


@contextlib.contextmanager
def _parent(project, path):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with contextlib.ExitStack() as stack:
        fd = os.open(project, flags)
        stack.callback(os.close, fd)
        for part in path.parts[:-1]:
            fd = os.open(part, flags, dir_fd=fd)
            stack.callback(os.close, fd)
        yield fd


def _regular(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("expected a single regular file")


def _write(fd, target, data, approved):
    try:
        info = os.stat(target, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        info = None
    if info:
        _regular(info)
    if not approved and (info or _MANIFEST.fullmatch(target)):
        raise ApprovalRequired("approve file replacement or dependency change")
    temp = ".write-" + secrets.token_hex(16)
    out = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd)
    try:
        with os.fdopen(out, "wb") as f:
            f.write(data)
            if info:
                os.fchmod(f.fileno(), info.st_mode & 0o777)
            f.flush()
            os.fsync(f.fileno())
        if info:
            os.replace(temp, target, src_dir_fd=fd, dst_dir_fd=fd)
        else:
            # Creation must never replace a file that appeared after the check.
            os.link(temp, target, src_dir_fd=fd, dst_dir_fd=fd)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=fd)
    return {"bytes": len(data)}


class Tools:
    def __init__(self, project: Path, *, policy=None, extensions=None, isolated=None):
        """isolated(path) -> bool marks a private worktree and reports paths git would not deliver."""
        self.isolated = isolated
        self.project = project.resolve(strict=True)
        self.policy = policy
        self.extensions = dict(extensions or {})
        if {"read", "write"} & self.extensions.keys():
            raise ValueError("cannot override file tools")

    def execute(self, task, role, call, *, approved=False):
        if (not isinstance(call, dict) or set(call) != {"name", "args"}
                or not isinstance(call["name"], str) or not isinstance(call["args"], dict)
                or type(approved) is not bool):
            raise ValueError("invalid tool request")
        name, args = call["name"], call["args"]
        if not all(isinstance(source.get("tools"), list) and name in source["tools"]
                   for source in (task, role)):
            raise ValueError("tool permission denied")
        check_secrets(call)
        if name not in ("read", "write") and name not in self.extensions:
            raise ValueError("unknown tool")
        if self.policy is not None:
            reason = self.policy(task, role, call)
            if reason is not None:
                if not isinstance(reason, str) or not reason.strip():
                    raise ValueError("invalid approval policy result")
                if not approved:
                    raise ApprovalRequired(reason)
        if name in self.extensions:
            if not approved:
                raise ApprovalRequired("approve external tool operation")
            result = self.extensions[name](args)
            check_secrets(result)
            return result

        if name == "read":
            offset, limit = args.get("offset", 0), args.get("limit", _LIMIT)
            if ("path" not in args or args.keys() - {"path", "offset", "limit"}
                    or type(offset) is not int or offset < 0
                    or type(limit) is not int or limit <= 0):
                raise ValueError("invalid read arguments")
        elif set(args) != {"path", "content"} or not isinstance(args["content"], str):
            raise ValueError("invalid write arguments")
        path = check_scope(task, args["path"], write=name == "write")
        if name == "write" and self.isolated and self.isolated(path):
            raise ValueError("path is ignored by git and would not be delivered")
        try:
            with _parent(self.project, path) as fd:
                if name == "write":
                    data = args["content"].encode()
                    if len(data) > _LIMIT:
                        raise ValueError("write limit exceeded")
                    return _write(fd, path.name, data, approved or self.isolated is not None)
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                with os.fdopen(os.open(path.name, flags, dir_fd=fd), "rb") as f:
                    _regular(os.fstat(f.fileno()))
                    data = f.read(_LIMIT + 1)
                    if len(data) > _LIMIT:
                        raise ValueError("read limit exceeded")
                    text = data.decode()
                    check_secrets(text)
                    return {"content": text[offset:offset + limit]}
        except (OSError, UnicodeError):
            raise ValueError("file access failed") from None
