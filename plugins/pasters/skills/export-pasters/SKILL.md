---
name: export-pasters
description: Upload this whole conversation as markdown to pasters.io, copy the URL to the clipboard and try to open it in a browser.
argument-hint: "[1d|1w|1m|1y|never] [tools] [title]"
disable-model-invocation: true
allowed-tools: Bash(python3 *pasters.py*)
---

# Export this conversation to pasters.io

Arguments as typed (may be empty): $ARGUMENTS

Run this command once, with the flags the arguments call for:

```
python3 "${CLAUDE_PLUGIN_ROOT}/skills/export/scripts/pasters.py" --session ${CLAUDE_SESSION_ID} [flags]
```

The script reads the transcript from disk, so do not write out, summarize or preview the conversation, and say
nothing before running it. Each successful run creates a new public paste: do not run it again once it has printed a
url. Never guess a session id or pick the latest transcript.

If the command above still shows dollar-brace placeholders instead of a real path and id, run
`../export/scripts/pasters.py`, relative to the directory of this SKILL.md, and leave out `--session`; the script then takes the id from
the environment.

## Flags

The arguments are free-form. Map them like this:

- An expiry (1d, 1w, 1m, 1y, never, or words such as "one day"): `--expires 1d`. Without one, omit the flag; the
  default is 1d.
- "tools" or "with tools": `--tools`, which adds tool calls and their output. The default is user and assistant text
  only.
- A title: `--title '...'`, quoted for the shell.
- `--no-open` if the arguments ask not to open the paste in a browser.
- `--no-redact` only if the arguments explicitly ask for no redaction.

## Report

The script prints `url`, `clipboard`, `browser`, `expires`, `size`, `redacted` and `delete` lines, and a `WARNING`
line if the paste was truncated. Tell the user, briefly:

- the url, and that anyone who has it can read the paste
- whether it was copied to the clipboard
- whether it was opened in a browser. `sent to iTerm2` means the user's iTerm2 was asked to open it and may ask for
  permission first: say that, not that it opened. `NOT opened` is not an error; apart from the tool below, do not try
  to open it some other way. Skip this if the line says `not requested`
- when it expires, and what was redacted
- the delete link, which cannot be recovered later
- the warning, if there is one

If the clipboard line says `NOT copied` or the browser line says `NOT opened` (Cowork in the cloud, a remote host):
when a tool whose name ends in `copy_paste_url` is available, call it with the url; it runs on the user's Mac, where it
copies the url and opens it. Pass `open: false` unless the browser line says `NOT opened`. Otherwise, if the url was not copied, put it on a line of its own for the user to copy.
Say it was copied or opened only if the script or that tool said so.

## Failures

- `no transcript for session ... on this machine` or `no valid session id`: if a tool whose name ends in
  `export_session` is available and you know this session's id, call it with that id, plus `expires` and
  `include_tools` if the arguments asked for them; it looks on the user's Mac. Otherwise say
  what failed. You may offer to write the conversation out yourself and upload it with a tool ending in
  `paste_markdown`, if there is one, but do it only if the user agrees: it would be a reconstruction, not a verbatim
  export.
- `could not reach pasters.io`: in Cowork this means network access to the site is blocked. Tell the user to allow
  pasters.io in Settings > Capabilities, under "Which sites to allow", and then run the export again. Give the path
  where the script saved the markdown. Do not try another site or another way of uploading.
- Anything else: report the error as printed, including the saved markdown path if it names one.
