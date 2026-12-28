# Security and human approval

Use a trusted project, trusted runtime executable and operator-reviewed verification commands. Run untrusted code in a disposable environment with restricted filesystem access, network egress and credentials. Keep the harness home outside the project and restrict it to its operator. Run state can include complete tool results, proposed file contents, memory and approval records.

## Where controls apply

| Boundary | Enforced behavior | Operator responsibility |
| --- | --- | --- |
| Tool request | The broker requires the tool in both the assigned role and the task. An unknown tool fails even with approval. | Grant only the necessary names and paths. |
| Local files | Only UTF-8 reads and writes up to 1 MiB under explicit task paths. Links and special files are denied. | Protect the project from concurrent external writers and mount changes. |
| Execution and network | No built-in agent tool for either. Extensions always need approval. | Inspect the code behind each extension and isolate it. |
| Runtime process | Separate temporary working directory, argument vector, minimal environment, time and output limits. | The process retains the operating system permissions of the user, including network access. |
| Verification process | Only trusted plan or CLI commands run. The harness records process results independently. | Commands execute in the project and can run project code. Isolate tests and keep gate definitions outside agent write scope. |

The harness passes a system search path, a locale and a bytecode setting to child processes. Never put credentials in arguments, goals, plans, answers, configuration or session handles. Use a trusted runtime with a separate credential boundary if a provider requires authentication.

## File tools

A task granting `"tools": ["read", "write"]` and `"paths": ["src", "notes.txt"]` can access files under `src` and the path `notes.txt` when the role permits both operations. Paths must be project-relative, with no empty, dot or parent components or backslashes. Parent directories must exist. The broker opens each directory without following links and checks for a single regular file. It creates new files privately and replaces existing files atomically after approval. Replacement preserves ordinary permission bits. Ownership, extended attributes and ACLs can change.

| Tool | Arguments | Result |
| --- | --- | --- |
| `read` | `{"path":"src/file.txt"}` | `{"content":"example"}` |
| `write` | `{"path":"notes.txt","content":"example"}` | `{"bytes":7}` |

For smaller reads, supply an optional nonnegative integer `offset` and positive integer `limit` in Unicode code points. The default reads from the start to the end. Every request checks the full file against the 1 MiB cap and scans all decoded text for secrets before returning a page. A recognized secret anywhere in the file blocks every page.

Protected names include source control metadata, common credential directories, private keys and environment files. Sanitized `.env.example`, `.env.sample` and `.env.template` files still undergo content checks. The broker and bundled command adapter reject recognized credential assignments, common access token formats, private key markers and known credential values of at least eight characters from the parent environment. Detection is heuristic. It may miss novel formats, encoded values or secrets split across events. Child processes and custom providers can bypass these checks. Gate evidence contains stream hashes and a redacted tail of at most 8 KiB per stream. A retry receives that tail as untrusted data. Project code controls this text, so a worker can still be influenced by it.

## Git worktrees

In a git project, tools, runtimes and gates use a worktree owned by the run. Writes inside the task scope proceed without an approval per file. External extensions still require one. Writes to ignored paths are refused because they would not be delivered. The combined diff blocks once for approval, bound to its SHA-256. Delivery is refused if a file changed outside every task's scope. The harness calls git with hooks and file system monitors disabled.

**A worktree is not a sandbox.** It separates changes for review. It does not limit what a process can read, write or contact.

## Approval workflow

1. An extension call or, outside a git worktree, a replacement or recognized dependency manifest write raises `ApprovalRequired` before its side effect. The engine persists the pending request and returns a blocked task.
2. Inspect the task's `approval.call` in the run's `state.json`, the current file or external target and the requested effect. Check for concurrent changes. Approval binds the operation and arguments. It does not freeze the target's contents.
3. To authorize that request, run `scripts/run.sh --resume "$run" --approve "$id"` with the exact pending ID. Leave it blocked if the effect is unsafe. An answer, a worker message or a previous approval cannot authorize another call.
4. The engine records consumption before execution. Check for partial effects after interruption. See [recovery](docs/RECOVERY.md).

For Python integrations, `Tools(project, policy=policy, extensions=handlers)` accepts an additional `policy(task, role, call)` that returns a nonempty reason to require approval, returns `None` to continue or raises `ValueError` to deny. The policy cannot waive built-in restrictions. A trusted handler maps an argument dictionary to a JSON result. Register only reviewed handlers and validate the target and arguments inside each one. Deletion, deployment, payments, external messages and credential changes have no default handler. Registering one requires explicit grants and per-call approval.

## Limits

The command adapter provides process hygiene. There is no built-in OS sandbox, network firewall, interactive hook, full secret scanner or tamper-proof audit log. Other processes with the same privileges can access state. A command may spawn descendants outside its process group. Protect trusted code and verification scripts from changes by workers, including indirect changes through source imports or build scripts. Use a separate account, container or virtual machine with resource limits for work that crosses a trust boundary.

If a credential might have escaped, stop the run, restrict access to affected artifacts and rotate the credential through the authorized service. Report vulnerabilities privately to the maintainers with a minimal redacted reproduction.
