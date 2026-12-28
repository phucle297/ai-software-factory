# Contributing

Use Python 3.10 or newer on a POSIX host with Bash. There are no package installation steps. From the repository root run the following checks.

```bash
python3 -m unittest discover -s tests -v
python3 -m compileall -q harness adapters scripts examples tests
for file in install.sh scripts/*.sh; do bash -n "$file" || exit 1; done
git diff --check
```

GitHub Actions runs these checks on Linux and macOS with Python 3.10 and the latest stable version.

The tests use disposable directories, actual SQLite databases, local executables and deterministic runtimes. They must run offline and must never install into a developer's real home. Use `FACTORY_HOME="$(mktemp -d)" ./scripts/run.sh --demo` for a manual smoke test. Review the generated state, trace and work product together.

Two smoke tests call a real coding agent and are skipped by default. Each fixes one small bug in a temporary repository and prints the cost, or the token counts if the CLI reports no cost. They use your signed-in CLI and are billed to your account. Set the variable to a model id.

```bash
AISF_LIVE_CLAUDE=claude-haiku-5-5 python3 -m unittest tests.test_live -v
AISF_LIVE_CODEX=MODEL_ID python3 -m unittest tests.test_live -v
```

## Making a change

- Keep domain and scheduling code independent from adapters. Add new integrations at the composition root. State capability requirements explicitly and document what happens when a feature is missing.
- Keep the wire format, artifact schema and run schema distinct. Validate data before using it. For incompatible changes document migration, rejection and recovery behavior. Include interrupted runs and consumed attempts in regression tests.
- Test permission checks before side effects. Test the actual verification process and an intentionally false success claim. Keep arbitrary command arguments out of model-controlled fields. Review logging for sensitive data.
- Exercise both the source checkout and installed scripts when changing layout. Preserve the shared home and opt-in behavior. Avoid unrelated edits and new dependencies without a concrete need.
- Document evidence, unsupported environments and remaining risks. A passing fixture does not establish compatibility with a live model or a secure OS sandbox.

There is no bundled static type checker or linter. Projects can supply these as explicit verification commands. Report only checks actually executed.
