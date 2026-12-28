# Security and human approval

Use a trusted project, trusted runtime executable and operator-reviewed verification commands. Run untrusted code in a disposable environment with restricted filesystem access, network egress and credentials. Keep the harness home outside the project and restrict it to its operator. Run state can include complete tool results, proposed file contents, memory and approval records.

## What the harness does not contain

- **Gates execute agent-written code on your host.** A test suite imports the files a worker has just written. That code runs as your user, with your files and network, before you review the diff. The `check` tool does the same during a task. This includes checks requested by Codex, which run outside its sandbox.
- **Setup commands run on your host** as your user, including dependency install scripts.
- **`gate_env` values reach agent-written code.** Do not pass credentials unless the tests need them. Output masking recognizes only values whose variable name looks like a credential, such as `API_TOKEN`.
- **Claude Code and Codex run with your user's permissions.** Their own permission checks and sandbox are the only limits while they run. The harness inspects the worktree afterwards. It cannot see or undo changes elsewhere, including your checkout, your home directory, ignored files and shared git configuration.
- **A worktree is not a sandbox.** It separates changes for review. It does not limit what a process can read, write or contact.

Run the whole harness in a disposable container or virtual machine for untrusted work. To isolate only the gates, set a trusted `gate_prefix` in `harness.json`.

```json
{"gate_prefix": ["/opt/aisf/gate-in-container"]}
```

The harness puts this argument array in front of every gate command, for both verification and `check`. It starts in the project or worktree directory. For example, the wrapper script can contain the following line.

```sh
exec docker run --rm --network none --user "$(id -u):$(id -g)" -v "$PWD:$PWD" -w "$PWD" my-test-image "$@"
```

Stopping the harness kills the wrapper process. Make sure the container also stops, for example with a time limit inside it. `gate_prefix` does not cover setup, runtimes or your own executables. A worktree's `.git` file points to the main repository, so git commands inside such a container need that path mounted as well.

## Where controls apply

| Boundary | Enforced behavior | Operator responsibility |
| --- | --- | --- |
| Tool request | The broker requires the tool in both the assigned role and the task. An unknown tool fails even with approval. | Grant only the necessary names and paths. |
| Local files | Only UTF-8 files up to 1 MiB under explicit task paths. Links and special files are denied. | Protect the project from concurrent external writers and mount changes. |
| Execution and network | No agent tool accepts a command or a URL. `check` can only run a gate the operator defined for the task. Extensions always need approval. | Inspect the code behind each extension and isolate it. |
| Command runtime | Separate temporary working directory, argument vector, minimal environment, time and output limits. | The process retains the operating system permissions of the user, including network access. |
| Claude Code and Codex | Runs alone in the worktree with an allowlisted environment and the CLI's own permission checks. Every change is compared with the task scope and undone on a violation. | Review `bypass_permissions` and the CLI's configuration. The process keeps your user's permissions. |
| Verification process | Only trusted plan or CLI commands run. The harness records process results independently. | Commands execute in the project and can run project code. Isolate tests and keep gate definitions outside agent write scope. |

The harness passes a system search path, a locale and a bytecode setting to child processes. Gates and setup also get the variables in [`gate_env`](docs/VERIFICATION.md#gate-environment). Never put credentials in arguments, goals, plans, answers, configuration or session handles. The Claude Code and Codex adapters add only the variables named in their `env` allowlist and mask those values in errors and summaries. For other providers, use a trusted runtime with a separate credential boundary.

## File tools

A task granting `"tools": ["read", "write"]` and `"paths": ["src", "notes.txt"]` can access files under `src` and the path `notes.txt` when the role permits both operations. Paths must be project-relative, with no empty, dot or parent components or backslashes. Parent directories must exist. The broker opens each directory without following links and checks for a single regular file. It creates new files privately and replaces existing files atomically after approval. Replacement preserves ordinary permission bits. Ownership, extended attributes and ACLs can change.

| Tool | Arguments | Result |
| --- | --- | --- |
| `read` | `{"path":"src/file.txt"}` | `{"content":"example"}` |
| `write` | `{"path":"notes.txt","content":"example"}` | `{"bytes":7}` |
| `edit` | `{"path":"src/a.py","old":"x = 1","new":"x = 2"}` | `{"bytes":6,"replaced":1}` |
| `list` | `{"path":"src"}` | `{"files":["src/a.py"],"truncated":false}` |
| `grep` | `{"pattern":"def \\w+","path":"src"}` | `{"matches":[{"path":"src/a.py","line":3,"text":"def run():"}],"truncated":false,"skipped":0}` |
| `check` | `{"name":"unit"}` | `{"name":"unit","status":"failed","exit_code":1,"stdout_tail":"...","stderr_tail":"","final":false,"changed":[]}` |

- `edit` replaces one exact string. It fails if the text is missing or occurs more than once.
- `list` returns at most 1,000 regular files, with optional `limit` and `offset`. Without `path` it covers all task paths. In a git project it omits ignored files.
- `grep` uses Python regular expressions, or plain text with `"literal": true`. It returns at most 200 matches from up to 32 MiB of text. The search runs in a child process that is stopped after ten seconds, so a slow pattern cannot stall the run. `skipped` counts binary, oversized or secret-bearing files.
- `check` runs one of the task's own gates by name. The worker sees the names in `task.checks` and cannot pass a command. Output is redacted and bounded. In a worktree, file changes made by the gate are undone. A passing check is never evidence.

`list` and `grep` hide links, special files and protected names. Results are also capped at about 32 KiB. The bundled `swe` role may use every tool. `qa` may use `read`, `list`, `grep` and `check`. Other roles may use `read`, `list` and `grep`.

A correctable mistake, such as a missing file, an invalid argument or an ambiguous edit, returns `{"error":"..."}` to the worker and uses a step, not an attempt. A permission, scope, protected path or credential violation fails the attempt.

For smaller reads, supply an optional nonnegative integer `offset` and positive integer `limit` in Unicode code points. The default reads from the start to the end. Every request checks the full file against the 1 MiB cap and scans all decoded text for secrets before returning a page. A recognized secret anywhere in the file blocks every page and every edit.

Protected names include source control metadata, common credential directories, private keys and environment files. Sanitized `.env.example`, `.env.sample` and `.env.template` files still undergo content checks. The broker and bundled command adapter reject common access token formats, private key markers and known credential values of at least eight characters from the parent environment. An assignment to a name such as `password` or `api_key` is rejected only when its value is a quoted literal that looks like a real secret. Identifiers, calls, type annotations, references, ordinary words and obvious placeholders are allowed. An unquoted value, for example in YAML, and a weak password made of plain words are therefore not detected. Detection is heuristic. It may miss novel formats, encoded values or secrets split across events. Child processes and custom providers can bypass these checks. Gate evidence contains stream hashes and a redacted tail of at most 8 KiB per stream. A retry receives that tail as untrusted data. Project code controls this text, so a worker can still be influenced by it.

## Git worktrees

In a git project, tools, runtimes and gates use a worktree owned by the run. Writes inside the task scope proceed without an approval per file. External extensions still require one. Writes to ignored paths are refused because they would not be delivered. The combined diff blocks once for approval, bound to its SHA-256. Delivery is refused if a file changed outside every task's scope. The report sets `possible_credentials` if the diff matches the secret patterns. The harness calls git with hooks and file system monitors disabled.

## Approval workflow

1. An extension call or, outside a git worktree, a replacement or recognized dependency manifest write raises `ApprovalRequired` before its side effect. The engine persists the pending request and returns a blocked task.
2. Inspect the task's `approval.call` in the run's `state.json`, the current file or external target and the requested effect. Check for concurrent changes. Approval binds the operation and arguments. It does not freeze the target's contents.
3. To authorize that request, run `scripts/run.sh --resume "$run" --approve "$id"` with the exact pending ID. Leave it blocked if the effect is unsafe. An answer, a worker message or a previous approval cannot authorize another call.
4. The engine records consumption before execution. Check for partial effects after interruption. See [recovery](docs/RECOVERY.md).

For Python integrations, `Tools(project, policy=policy, extensions=handlers)` accepts an additional `policy(task, role, call)` that returns a nonempty reason to require approval, returns `None` to continue or raises `ValueError` to deny. The policy cannot waive built-in restrictions. A trusted handler maps an argument dictionary to a JSON result. Register only reviewed handlers and validate the target and arguments inside each one. Deletion, deployment, payments, external messages and credential changes have no default handler. Registering one requires explicit grants and per-call approval.

## Limits

The command adapter provides process hygiene. There is no built-in OS sandbox, network firewall, interactive hook, full secret scanner or tamper-proof audit log. Other processes with the same privileges can access state. A command may spawn descendants outside its process group. Protect trusted code and verification scripts from changes by workers, including indirect changes through source imports or build scripts. Use a separate account, container or virtual machine with resource limits for work that crosses a trust boundary.

If a credential might have escaped, stop the run, restrict access to affected artifacts and rotate the credential through the authorized service. Report vulnerabilities privately to the maintainers with a minimal redacted reproduction.
