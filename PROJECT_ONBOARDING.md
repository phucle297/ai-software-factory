# Project onboarding

Use this checklist for a new project or after major changes to its architecture, runtime or permissions. An interactive host can expose the checklist as `/project-onboarding` or accept an ordinary request. The bundled CLI does not register slash commands. Audit mode is read-only. Refresh mode revisits changed areas and preserves existing choices.

1. Identify the project root and owner, record the baseline and inspect existing guidance. Review prior decisions and open work before changing anything.
2. Agree on use cases, scope, acceptance criteria, high-risk operations and limits. Prefer reversible defaults.
3. Inspect the stack, architecture and existing tests. Run applicable baseline checks. Record missing coverage and assign disjoint scopes before scheduling concurrent tasks.
4. Choose trusted runtime executables, model constraints, permitted files and verification commands. Review the [guard coverage](HOOKS.md). Use OS isolation where required.
5. Prefer existing tools. Obtain explicit approval before installing external skills, with their source, purpose and permissions. No external skills are required for this distribution.
6. Keep shared configuration, roles, run artifacts and memory in the harness home. Use [memory](docs/MEMORY_ENGINE.md) for relevant decisions and record their provenance. Keep the project opt-in limited to the shared session pointer.
7. Report readiness, observed checks, unresolved risks and owner decisions. Repeat only affected checks when tooling changes.

The installer handles distribution files and opt-in. It does not perform this review, configure a provider or assert that the project is ready.
