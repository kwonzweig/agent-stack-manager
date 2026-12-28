# Check a project's minimum

Use this opt-in command from a trusted project with a reviewed source inventory. Run it once per app in use. It reads the current user's installation and keeps other installed skills. The dashboard, CC Switch export and Paperclip export never invoke it.

```sh
python -m asm_app.minimum --preset ./asm-preset --app codex
python -m asm_app.minimum --preset ./asm-preset --app codex --apply
python -m asm_app.minimum --preset ./asm-preset --app claude --apply
```

Python 3.11+, the dependencies in pyproject.toml, Git and the selected client are required. Use an absolute preset path outside the project. The default working directory is the actual invocation directory. Pass `--cwd` to test another one.

## Inputs

Keep these three files in the consuming project. Review the source code before accepting a revision. Applying a preset trusts that code, including its local MCP server.

* `packages/<preset>/apm.yml` holds the normal ASM dependencies and `x-app-selections`. Every published skill of a required repo must be selected for the target.
* `minimum.yml` selects the minimum and reviewed GitHub commits, separate from branch-based exports. Required keys are shown below. Optional `stackPins` uses the same format as `required` for sources inherited from a stack. Set `manager.includePublishedSkills` to true to include the manager's own published skills at its revision.
* `expected.json` maps each owner/repo to its `commit` and a `skills` object mapping the declared name to `skills/<name>/SKILL.md` or `SKILL.md`. Generate this list from each reviewed tree. A mirror of the root skill counts once. The installer checks the publication layout before exposing a new checkout. Invalid or ambiguous source lists stop the check.
* For a repo with older installations and no receipts, you can add a `reuseCommits` array of reviewed full commit IDs to its entry in `expected.json`. During application, ASM compares an occupied skill file at the same relative path with those revisions. Only CRLF differences are ignored. Matches appear in `skills.reusedRevisions`. Missing skills always come from the primary commit. Local edits stay in place and appear in the conflict report.

```yaml
preset: example
targets: [codex, claude]
mode: add-missing-only
scope: user-global
manager:
  git: https://github.com/kwonzweig/agent-stack-manager
  commit: <reviewed manager commit>
required:
  owner/repository: <full 40-character commit>
```

The optional Windows adapter for [WARUDO Agent Bridge](https://github.com/StudioRaming/warudo-agent-bridge) expects a `bridge` mapping with `repo` and `id: warudo-agent-bridge`. Include that repo in `required`, the local stdio server in the APM selection, and its reviewed `commit`, `bin`, `version` and full `tools` list in the inventory. The client needs Node 20+. It can register without the game. Only pass `--warudo-exe <absolute-path>` after the target has been identified. Missing runtime files can be added only while the application is closed. Existing runtimes are compared with the reviewed bundle. Live checks read status, scene and plugins. They do not acquire a write lease.

## Behavior

A per-user lock serializes additions. Complete sources go under `~/.asm/sources/<owner>/<repo>/<commit>`. Each missing skill gets a directory link in `~/.agents/skills` for Codex or the Claude Code user skills folder. Existing receipts, occupied paths, project copies, exclusions and other apps are preserved. Check conflicts individually. Fixing an occupied path, replacing a profile or upgrading an existing skill is outside this command. A failed batch can leave verified additions in place. Run again to pick up the rest.

The JSON result separates additions, fresh client discovery and live connectivity. Codex checks enabled paths from a neutral folder, the repo and actual working directory. A temporary Codex thread can enumerate the registered MCP and verify the active PID without a model turn. Claude Code uses a user-only initialization handshake for commands. Check Claude MCP in the active client separately.

Exit 1 indicates a setup error. Exit 2 indicates unresolved requirements, including a pending runtime. Exit 0 covers the automated checks. A running worker must still compare its own roster and use a relevant skill. If that worker can only open a file or run a CLI, report that limitation. Avoid forcing a restart. On a second pass, verify that both additions lists are empty.
