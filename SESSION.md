# Shared AISF session instructions

Resolve these paths against this installation. Read [PHILOSOPHY.md](PHILOSOPHY.md) and [HOOKS.md](HOOKS.md) first. Consult [README.md](README.md) for the supported execution modes and [PROJECT_ONBOARDING.md](PROJECT_ONBOARDING.md) when onboarding.

An explicit role assignment or delegated task takes precedence. Workers read only their [role](agents/) and the relevant task contract. In an unassigned interactive session, coordinate as the [orchestrator](agents/orchestrator.md). Choose the fewest roles needed. Keep direct work for simple changes and seek independent checks for substantive work. Interactive replies can use ordinary prose. The [runtime protocol](docs/RUNTIME_ADAPTERS.md) applies to scripted workers only.

Keep shared configuration, role definitions, memory and runs in the shared installation. The project's opt-in is a pointer in AGENTS.md. Do not install project hooks or copy shared policies into the target. Removing the pointer opts out new interactive sessions and leaves explicit runs alone.

For a continuation, identify the run directory from the owner's request. Inspect its report and referenced artifacts before resuming through scripts/run.sh --resume. Do not guess a run from conversation history or start over to bypass a consumed budget. Workers must not recursively invoke the harness.
