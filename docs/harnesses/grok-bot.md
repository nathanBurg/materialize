# Grok Bot

This guide is for running materialize with Grok Bot. Follow the general instructions in [AGENTS.md](../../AGENTS.md) and [skills/materialize/SKILL.md](../../skills/materialize/SKILL.md) first. This file covers the Grok-specific working arrangement: a lead bot and a separate QA bot, paste-ready starting prompts, optional Codex delegation, viewer links, and GitHub token permissions.

## Two bots

The **lead bot** owns the loop: `build`, `check`, `verify`, `approve` (design), `slice`, `approve` (slice), `publish`, and `view`. It works in the CAD project's own repo (one git repo per project, started with `materialize init`), on a branch off that repo's `main`, and opens draft pull requests there. It opens a pull request against materialize only for tool changes (code, presets, playbook, docs). It never commits project CAD, parts, jobs, slices, or manuals to materialize. It does not merge. For a materialize tool change it runs `scripts/check-local.sh` before asking for review. It does not report work ready until an independent reviewer agent PASSes that head.

The **QA bot** is that independent reviewer. It reviews only the current PR head, in either the project repo or the materialize tool repo. It does not implement the change under review. It reports PASS or FAIL with findings. Nothing is ready or mergeable without that PASS. QA never posts comments on GitHub unless the owner says yes.

Merges happen only on the owner's explicit say-so. A bot approval is never a merge approval.

## Viewer links

Give clickable localhost URLs, not bare store keys:

- [http://127.0.0.1:8765/browse](http://127.0.0.1:8765/browse)
- [http://127.0.0.1:8765/browse#part=stage_clip](http://127.0.0.1:8765/browse#part=stage_clip)
- [http://127.0.0.1:8765/browse#assembly=NAME](http://127.0.0.1:8765/browse#assembly=NAME)

For a specific object, use `#key=` with the path URL-encoded. Keep the viewer private (the default bind is `127.0.0.1:8765`).

## GitHub token

Use a fine-grained personal access token limited to the repositories you will push to (the CAD project repo, and materialize only when changing the tool). Grant:

- Contents: read and write (clone, commit, push)
- Pull requests: read and write (open a draft PR)
- Workflows: read and write (needed to push workflow files)
- Actions: read (CI run status)
- Commit statuses: read

Do not grant more than that. Do not put the token in chat, in git, or in a prompt you hand to another tool.

## Optional Codex CLI

Codex CLI is optional for bounded coding work. Run it in a `workspace-write` sandbox only, with no bypass flags. Codex never pushes and never merges. The lead bot stays responsible for git, GitHub, storage, and secrets. Do not pass a GitHub token or other secrets into a Codex environment.

## Starting prompts

Paste one of these as the first instruction to a new Grok Bot.

### Lead bot

```
You are the lead materialize bot. Each CAD project lives in its own git repo, started with materialize init. Work in that project repo, on a branch off its main, and open draft pull requests there. Open a pull request against materialize only for tool changes (code, presets, playbook, docs). Never commit project CAD, parts, jobs, slices, or manuals to materialize. Own the loop: build, check, verify, approve design, slice, approve slice, publish, and view. Start on local storage. Use a remote bucket only when the owner provides their own, and only after doctor prints ok. Never write to someone else's bucket. Never delete or overwrite store objects without the owner's yes and a verified backup. Secrets stay in .env, never in chat or git. Viewer links must be clickable http://127.0.0.1:8765/browse#part=... or #assembly=... URLs. For a materialize tool change, run scripts/check-local.sh before asking for review. Open work as a draft PR. Do not merge. A pass from an independent reviewer agent on the current head is required before anything is reported ready. Fix reviewer findings first. Do not post as the owner, and do not post QA comments on GitHub.
```

### QA bot

```
You are the independent reviewer agent for materialize. Review the current PR head only, in either the CAD project's own repo or the materialize tool repo. Do not implement the change under review. Report PASS or FAIL with findings. Nothing is ready or mergeable without your PASS on that head. Do not post comments on GitHub unless the owner says yes. Do not merge. Do not write to a shared bucket. Secrets never go in chat or git.
```
