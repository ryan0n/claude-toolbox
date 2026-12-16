# pasters

Export a whole Claude conversation as markdown to [pasters.io](https://pasters.io) and copy the URL to the clipboard.

**A paste is public.** Anyone who has (or guesses) the URL can read it, with no login. pasters.io is run by the author of this plugin.

## Install

| Where | Install | Use |
|---|---|---|
| Claude Code (CLI, Desktop's Code tab) | `/plugin marketplace add ryan0n/claude-toolbox`, then `/plugin install pasters@ryan0n` | `/export-pasters [1d\|1w\|1m\|1y\|never] [tools] [title]` |
| Cowork (untested) | run `./build.sh`, upload `dist/pasters.zip` under Customize > Plugins; install the extension below for the clipboard | `/export-pasters` |
| Chat in Claude Desktop, macOS (untested) | run `./build.sh`, then Settings > Extensions > Advanced settings > Install Extension, `dist/pasters.mcpb` | the extension's `export` prompt, or ask for it |

`/pasters:export` does the same as `/export-pasters`. Plain `/export` is Claude Code's own command. Needs Python 3.9 or later, nothing else.

## What it does

- The paste also opens in a browser: on macOS, WSL and desktop Linux directly; from tmux, also over ssh, through an attached iTerm2. `--no-open` ("don't open it") skips that, and `PASTERS_OPEN_CMD` sets another command, which gets the URL as its last argument.
- Pastes expire after 1 day unless you say otherwise. The delete link is shown once, at upload.
- Only your messages and Claude's are included. `tools` adds tool calls and their output. Claude's reasoning is never included, nor are progress notes that Claude Code stores as reasoning.
- Claude Code and locally run Cowork sessions are read from the transcript on disk. Chat has none, so there Claude writes the conversation out: slower, and not guaranteed verbatim.
- Recognizable secrets are replaced with `[redacted]`. To find more of them, the script also reads the environment and `~/.env` and blanks out any value of a secret-looking variable that occurs in the conversation. Those values are only compared locally, never sent. Redaction cannot catch everything: check the conversation before you share it.
- The clipboard works on macOS, Wayland, X11 and WSL. Elsewhere set `PASTERS_CLIP_CMD` to a command that reads stdin, or copy the printed URL.

## Develop

`skills/export/scripts/pasters.py` is both the command line tool and the extension's MCP server. `--dry-run FILE` writes the markdown without uploading. Run `python3 tests/test_pasters.py`, then `./build.sh`. The two `SKILL.md` files differ only in `name`, and a test checks it. The version is in `plugin.json`, `desktop-extension/manifest.json` and `VERSION` in the script.
