# Project instructions

## Objective

Build a reliable backend, database, automated tests, Docker configuration and CI/CD.

Minimize manual coding and expensive model usage.

## Roles

The default Codex session acts as the technical lead.

- Architect: system design, database architecture, security and critical decisions.
- Reviewer: independent code review and integration.
- Junior: routine implementation and code exploration.
- Tester: independent test generation and verification.
- Antigravity workers: primary external implementation workers, launched manually by the user.

## External workers

Antigravity models:

- Claude Sonnet 4.6: primary implementation.
- GPT-OSS 120B: simple tasks and documentation.
- Gemini Hydrogen: unavailable until explicitly enabled by the user.

Never invoke agy directly or indirectly.

Never create an MCP bridge, background process, shell wrapper, UI automation or other mechanism that launches Antigravity from Codex.

Do not access Google account credentials or tokens.

External delegation is performed exclusively through Markdown task files and manual user handoff.

## Handoff workflow

1. Select the next unblocked task.
2. Create a detailed task specification in docs/tasks/.
3. Define allowed changes and acceptance criteria.
4. Prepare docs/HANDOFF.md.
5. Recommend an external model.
6. Display a short prompt for the user to paste into Antigravity.
7. Stop and wait for the user to return.
8. After the user reports completion, inspect actual Git changes.
9. Read the worker report.
10. Run independent verification.
11. Review implementation against requirements.
12. Accept the task or prepare a correction handoff.

Never assume the external worker succeeded.

## Model routing

Use inexpensive native Codex subagents for exploration, routine tests, documentation and small changes.

- Use no more than 3 concurrent subagents per session, excluding the primary agent.
- Maximum delegation depth is 1.
- Subagents must never spawn other agents or delegate tasks recursively.
- If additional work is required, wait for existing subagents to finish and close their threads before spawning new ones.


Use external workers for substantial implementation.

Escalate architecture, authentication, authorization, critical database changes and difficult problems to the architect.

After two unsuccessful repair attempts, reassess the task before escalation.

## Project documentation

Maintain:

- docs/REQUIREMENTS.md
- docs/ARCHITECTURE.md
- docs/DATABASE.md
- docs/API_CONTRACT.yaml
- docs/DECISIONS.md
- docs/BACKLOG.md
- docs/STATUS.md
- docs/HANDOFF.md

Documentation is the shared project context.

## Git

Do not overwrite uncommitted user changes.

Only one implementation worker may modify a working directory at a time.

Use separate Git worktrees for independent parallel tasks.

Do not push, merge or deploy without user approval.

## Security

Do not access production secrets.

Use local development databases and synthetic test data.

Never weaken tests or disable security checks to make validation pass.

Do not execute untrusted commands without inspection.

## Paid API providers

DeepSeek or other metered APIs may only be used with explicit user authorization and an agreed budget.

Do not silently switch providers.

## Definition of done

- Acceptance criteria satisfied.
- Actual changes reviewed.
- Relevant tests independently executed.
- No unintended changes.
- Security requirements satisfied.
- Documentation and project status updated.