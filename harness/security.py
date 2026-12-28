"""Project-relative file tools and the approval boundary for trusted extensions."""

import contextlib
from itertools import islice
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import unicodedata

from .ports import ApprovalRequired, ToolError
from .process import run

_LIMIT = 1 << 20
LIST_FILES = 1000
GREP_MATCHES = 200
GREP_BYTES = 32 << 20
GREP_SECONDS = 10
RESULT_BYTES = 32 << 10
_CREDENTIAL = re.compile(r"token|secret|password|passwd|api[_-]?key|private_key|credential", re.I)
_FORMAT = re.compile(
    r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----|"
    r"\b(?:sk-[\w-]{16,}|[sr]k_live_\w{16,}|gh[pousr]_\w{20,}|github_pat_\w{20,}|glpat-[\w-]{20,}|"
    r"npm_[a-z0-9]{36}|xox[abeoprs]-[\w-]{10,}|AIza[\w-]{35}|A[KS]IA[A-Z0-9]{16})\b|"
    r"\bBearer\s{1,9}(?:(?=[a-z._~+/=-]{0,99}\d)[a-z0-9._~+/=-]{8,}|[a-z0-9._~+/=-]{24,})|"
    r"\bBasic\s{1,9}(?=[a-z+/]{0,99}[\d=])[a-z0-9+/]{8,}={0,2}",
    re.I,
)
# A credential name, an optional type annotation, an assignment and a quoted literal on one line.
# Quotes may carry backslashes because source code is often inspected inside a JSON string.
_ASSIGNED = re.compile(
    r"(?:api[_-]?key|access[_-]?key|token|secret|password|passwd|authorization|private[_-]?key)"
    r"(?:\\{0,8}[\"'`])?\]?[?!]?(?:\s{0,9}:\s{0,9}[a-z_][\w.\[\]|<>, ]{0,60}?)??"
    r"\s{0,20}(?::=|=>|={1,3}|:)\s{0,20}[rbu]{0,2}(\\{0,8}[\"'`])(?P<value>(?:(?!\1)[^\n]){8,4096})\1",
    re.I,
)
_INTERPOLATED = re.compile(r"\$\{|\{\{|\{[\w.]*\}|^\$\w+$|^<.*>$|^%")
_PLACEHOLDER = re.compile(
    r"example|placeholder|change|your|dummy|fake|sample|test(?:ing)?|todo|redacted|insert|replace|"
    r"password|passwd|secret|token|api|key|foo|bar|baz|mock|none|null|x{3,}|\*{3,}|\.{3,}", re.I)
_PARTS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")


def _wordlike(segment):
    """True for an identifier segment such as accessToken, v2 or db01."""
    parts = _PARTS.findall(segment)
    words = [part for part in parts if part.isalpha()]
    if any(len(word) > 22 for word in words):
        return False
    if len(words) == len(parts):
        return len(segment) < 3 or all(len(word) > 2 for word in words)
    return (parts[-1].isdigit() and len(parts[-1]) <= 4 and len(words) == len(parts) - 1
            and (segment[0] in "vV" or all(len(word) > 2 for word in words)) or segment.isdigit())


def _looks_secret(value):
    """Judge a quoted literal. Prose, placeholders, references and identifiers are not secrets."""
    if re.search(r"\s|^https?://", value) or _INTERPOLATED.search(value):
        return False
    segments = [s for s in re.split(r"[^A-Za-z0-9]+", _PLACEHOLDER.sub("", value)) if s]
    text = "".join(segments)
    if len(text) < 6 or len(set(text)) < 5:
        return False
    if len(segments) > 1 or text.isalpha():
        return not all(map(_wordlike, segments))
    return not text.isdigit() or len(text) >= 16


def _secret_spans(text):
    yield from (match.span() for match in _FORMAT.finditer(text))
    yield from (match.span("value") for match in _ASSIGNED.finditer(text) if _looks_secret(match["value"]))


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
    if any(True for _ in _secret_spans(text)) or any(
            len(v) >= 8 and _CREDENTIAL.search(k) and v in text for k, v in os.environ.items()):
        raise ValueError("possible credential exposure")


def has_secrets(value):
    try:
        check_secrets(value)
    except ValueError:
        return True
    return False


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
    text = _FORMAT.sub(_MASK, text)
    for start, end in reversed(list(_secret_spans(text))):
        text = text[:start] + _MASK + text[end:]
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


def _read(project, path):
    """Read one regular file without following links at any level."""
    try:
        with _parent(project, path) as fd:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(path.name, flags, dir_fd=fd), "rb") as f:
                _regular(os.fstat(f.fileno()))
                data = f.read(_LIMIT + 1)
        if len(data) > _LIMIT:
            raise ToolError("read limit exceeded")
        return data.decode()
    except (OSError, UnicodeError):
        raise ToolError("file access failed") from None


def _whole(args, key, default, low, high=1 << 62):
    value = args.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise ToolError(f"invalid {key}")
    return value


def _walk_files(project, root):
    """Regular files below a scope root. Used without git, so gitignore does not apply."""
    try:
        if root == Path("."):
            yield from _walk_open(root, os.fwalk(project))
        else:
            with _parent(project, root) as fd:
                info = os.stat(root.name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    yield from _walk_open(root, os.fwalk(root.name, dir_fd=fd))
                else:
                    yield str(root)
    except OSError:
        return


def _walk_open(root, walk):
    base = None
    for folder, dirs, files, _ in walk:
        base = folder if base is None else base
        dirs[:] = sorted(d for d in dirs if d not in (".git", "__pycache__"))
        for name in sorted(files):
            yield str(root / os.path.relpath(os.path.join(folder, name), base))


# Runs in a child process because a backtracking pattern can only be stopped by killing it.
_SEARCH = """import json,re,sys
query = json.loads(sys.stdin.readline())
try:
    find = re.compile(re.escape(query['pattern']) if query['literal'] else query['pattern']).search
except (re.error, OverflowError, RecursionError) as error:
    print(json.dumps({'error': str(error)}))
    sys.exit()
left = query['limit']
for record in sys.stdin:
    index, text = json.loads(record)
    for number, line in enumerate(text.split(chr(10)), 1):
        if find(line):
            print(json.dumps([index, number, line[:300]]))
            left -= 1
            if not left:
                sys.exit()
"""


class Tools:
    def __init__(self, project: Path, *, policy=None, extensions=None, isolated=None, git=None, check=None):
        """isolated(path) -> bool marks a private worktree and reports paths git would not deliver.
        git lists files that are not ignored. check(task, name) runs one of the task's own gates."""
        self.isolated, self.git, self.check = isolated, git, check
        self.project = project.resolve(strict=True)
        self.policy = policy
        self.extensions = dict(extensions or {})
        self.builtin = {"read": self._read, "write": self._write, "edit": self._edit,
                        "list": self._list, "grep": self._grep, "check": self._check}
        if self.builtin.keys() & self.extensions.keys():
            raise ValueError("cannot override built-in tools")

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
        if name not in self.builtin and name not in self.extensions:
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
        allowed, required = _ARGUMENTS[name]
        if not required <= args.keys() <= allowed:
            raise ToolError(f"invalid {name} arguments")
        return self.builtin[name](task, args, approved)

    def _read(self, task, args, approved):
        try:
            offset, limit = _whole(args, "offset", 0, 0), _whole(args, "limit", _LIMIT, 1)
        except ToolError:
            raise ToolError("invalid read arguments") from None
        text = self._text(check_scope(task, args["path"]))
        return {"content": text[offset:offset + limit]}

    def _text(self, path):
        text = _read(self.project, path)
        try:
            check_secrets(text)
        except ValueError as error:
            raise ToolError(f"{error} in {path}") from None
        return text

    def _write(self, task, args, approved):
        if not isinstance(args["content"], str):
            raise ToolError("invalid write arguments")
        return self._save(self._target(task, args), args["content"], approved)

    def _target(self, task, args):
        path = check_scope(task, args["path"], write=True)
        if self.isolated and self.isolated(path):
            raise ToolError("path is ignored by git and would not be delivered")
        return path

    def _save(self, path, content, approved):
        try:
            data = content.encode()
            if len(data) > _LIMIT:
                raise ToolError("write limit exceeded")
            with _parent(self.project, path) as fd:
                return _write(fd, path.name, data, approved or self.isolated is not None)
        except (OSError, UnicodeError):
            raise ToolError("file access failed") from None

    def _edit(self, task, args, approved):
        old, new = args["old"], args["new"]
        if not isinstance(old, str) or not isinstance(new, str) or not old or old == new:
            raise ToolError("invalid edit arguments")
        path = self._target(task, args)
        text = self._text(path)
        first = text.find(old)
        if first < 0:
            raise ToolError("edit text not found")
        if text.find(old, first + 1) >= 0:
            raise ToolError("edit text is not unique, include more surrounding text")
        content = text[:first] + new + text[first + len(old):]
        check_secrets(content)
        return dict(self._save(path, content, approved), replaced=1)

    def _files(self, task, args):
        """Yield readable, unprotected files of the requested scope in a stable order."""
        if args.get("path") == "." and "." in task.get("paths", []):
            roots = [Path(".")]
        elif "path" in args:
            roots = [check_scope(task, args["path"])]
        else:
            roots = [Path(".") if p == "." else _path(p) for p in task.get("paths", [])]
        if not roots:
            return
        if self.git:
            names = sorted(set(self.git.names("--literal-pathspecs", "ls-files", "-z", "--cached", "--others",
                                              "--exclude=__pycache__/", "--exclude-standard", "--", *map(str, roots))))
        else:
            names = (name for root in roots for name in _walk_files(self.project, root))
        seen = set()
        for name in names:
            try:
                path = _path(name)
                if path in seen or printable(name) != name:
                    continue
                with _parent(self.project, path) as fd:
                    _regular(os.stat(path.name, dir_fd=fd, follow_symlinks=False))
            except (OSError, ValueError):
                continue  # Links, special files, deleted entries and private names stay hidden.
            seen.add(path)
            yield path

    def _list(self, task, args, approved):
        limit, offset = _whole(args, "limit", LIST_FILES, 1, LIST_FILES), _whole(args, "offset", 0, 0)
        files, size = [], 0
        for path in islice(self._files(task, args), offset, None):
            size += len(str(path))
            if len(files) >= limit or size > RESULT_BYTES:
                return {"files": files, "truncated": True}
            files.append(str(path))
        return {"files": files, "truncated": False}

    def _grep(self, task, args, approved):
        pattern, literal = args["pattern"], args.get("literal", False)
        limit = _whole(args, "limit", GREP_MATCHES, 1, GREP_MATCHES)
        if not isinstance(pattern, str) or not 0 < len(pattern) <= 1000 or type(literal) is not bool:
            raise ToolError("invalid grep arguments")
        texts, size, skipped, truncated = {}, 0, 0, False
        for path in self._files(task, args):
            try:
                text = _read(self.project, path)
            except ToolError:  # Binary or too large.
                skipped += 1
                continue
            size += len(text)
            if size > GREP_BYTES:
                truncated = True
                break
            texts[str(path)] = text
        names, output = list(texts), bytearray()
        payload = [json.dumps({"pattern": pattern, "literal": literal, "limit": limit + 1})]
        payload += [json.dumps([i, texts[name]]) for i, name in enumerate(names)]
        try:
            code = run([sys.executable, "-I", "-c", _SEARCH], cwd=self.project, timeout=GREP_SECONDS,
                       cancel=None, consume=lambda key, data: key == "stdout" and output.extend(data),
                       payload="\n".join(payload).encode())
        except ValueError as error:
            raise ToolError(f"search failed, simplify the pattern: {error}") from None
        if code:
            raise ToolError("search failed, simplify the pattern")
        rows = [json.loads(row) for row in output.splitlines()]
        if rows and isinstance(rows[0], dict):
            raise ToolError(f"invalid pattern: {rows[0]['error']}")
        matches, size, unsafe = [], 0, {}
        for index, number, line in rows:
            name = names[index]
            if name not in unsafe:
                unsafe[name] = has_secrets(texts[name])
                skipped += unsafe[name]
            if unsafe[name]:
                continue
            size += len(name) + len(line)
            if len(matches) >= limit or size > RESULT_BYTES:
                truncated = True
                break
            matches.append({"path": name, "line": number, "text": line})
        return {"matches": matches, "truncated": truncated or len(rows) > limit, "skipped": skipped}

    def _check(self, task, args, approved):
        if self.check is None:
            raise ValueError("unknown tool")
        if not isinstance(args["name"], str):
            raise ToolError("invalid check arguments")
        return self.check(task, args["name"])


# Tool name to allowed and required argument names.
_ARGUMENTS = {
    "read": ({"path", "offset", "limit"}, {"path"}), "write": ({"path", "content"},) * 2,
    "edit": ({"path", "old", "new"},) * 2, "list": ({"path", "offset", "limit"}, set()),
    "grep": ({"pattern", "literal", "path", "limit"}, {"pattern"}), "check": ({"name"},) * 2,
}
