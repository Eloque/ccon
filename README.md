# CCon — Claude Console Conductor

**One terminal dashboard for every Claude Code agent on your machine.** See what each one is doing, then press Enter to jump into its tmux pane.

![CCon listing nine Claude Code agents with a live preview of the selected one](docs/ccon-main.png)

If you run many Claude Code sessions at once, you know the problem: a dozen terminals, and you can't remember which one was fixing the flaky test. CCon lists them all in one place:

- **Every running agent, however you started it.** CCon reads Claude Code's own session registry, so you don't have to launch agents through it. Agents in tmux and in plain terminal tabs both show up.
- **What each agent is doing right now.** A one-line summary per agent, written by Haiku from the agent's recent conversation and refreshed when the conversation changes.
- **Enter to jump in.** For an agent in tmux, CCon switches you to its pane. Outside tmux, it attaches, and detaching (`prefix` + `d`) brings you back to CCon.
- **A live preview** of the selected agent: its tmux pane, or its last prompt and reply.
- **Move into tmux.** `m` takes an agent running in a plain terminal and resumes the same conversation in its own tmux session, so you can jump to it from then on.

It's a single Python file with no dependencies.

## Install

Requires Linux, Python 3.9+ and tmux. `wmctrl` is optional; it's used to raise terminal windows on X11.

```sh
pipx install git+https://github.com/Eloque/ccon
```

Or copy the single file onto your PATH:

```sh
curl -o ~/.local/bin/ccon https://raw.githubusercontent.com/Eloque/ccon/main/ccon.py
chmod +x ~/.local/bin/ccon
```

Try it without touching anything, using made-up agents:

```sh
ccon --demo
```

## Use

```sh
ccon
```

| Key | Action |
| --- | --- |
| `↑` `↓` / `j` `k` | Select an agent |
| `Enter` | Jump to it: switch to its tmux pane, or raise its terminal window |
| `/` | Filter by name, project, tmux session or summary |
| `m` | Move a plain-terminal agent into tmux (asks first) |
| `x` | Kill the agent (asks first). Also closes its tmux session, or only its pane if the session holds other work |
| `r` | Refresh now (it also refreshes every 1.5 s) |
| `q` / `Esc` | Quit |

### As a tmux popup

Add this to `~/.tmux.conf` to open CCon over whatever you're looking at with `prefix` + `a`:

```tmux
bind-key a run-shell "tmux display-popup -c '#{client_name}' -E -w 90% -h 85% 'ccon --popup --client #{client_name}'"
```

`--popup` closes CCon after you jump. The `run-shell` wrapper is needed because tmux doesn't expand `#{client_name}` inside `display-popup`, and without it CCon can't tell which terminal opened the popup.

### Flags

| Flag | |
| --- | --- |
| `--no-ai` | Don't generate summaries; show each session's original title instead |
| `--popup` | Quit after jumping |
| `--client <tty>` | The tmux client to switch (normally detected automatically) |
| `--demo` | Show made-up agents; nothing on your machine is read or changed |

## How it works

- **Finding agents.** Claude Code writes a small file per running session to `~/.claude/sessions/`, with its process ID, name, status, working folder and tmux pane. CCon reads these and checks each process is still alive. To place an agent in tmux, it matches the agent's terminal against `tmux list-panes`.
- **Summaries.** For each agent, CCon takes its last few messages and tool calls from the conversation log in `~/.claude/projects/` and asks Haiku for a one-line summary with `claude -p`. The call runs without your settings, hooks, MCP servers or tools, and without saving a session. Each call is roughly 600 to 2,000 input tokens. An agent gets a new summary only when its conversation has changed, at most once every 2 minutes. Busy agents wait until they're idle, unless their summary is more than 10 minutes old. Summaries are cached in `~/.cache/ccon/`, and nothing runs while CCon is closed. Use `--no-ai` to turn summaries off.
- **Moving to tmux.** `m` works only on idle agents, and asks before doing anything. CCon stops the process, waits for it to exit, then starts `claude --resume <session>` in a new detached tmux session with the same folder, flags and `ANTHROPIC_*`/`CLAUDE_*` environment variables. The original starting prompt isn't sent again. The old terminal tab is left at a shell prompt.

- **Killing.** `x` asks once, then sends the agent SIGTERM so its conversation is saved, and SIGKILL if it hasn't exited after 5 seconds. If the agent's tmux session contains nothing else, the session is closed. If it has other windows or panes, only the agent's pane is closed. For an agent in a plain terminal, the tab is left open at its shell. The conversation can still be resumed with `claude --resume <session>`.

![Selecting an agent in a plain terminal and moving it into tmux](docs/ccon-terminal-agent.png)

## Caveats

- **Unofficial.** CCon isn't affiliated with Anthropic. It relies on files Claude Code writes for its own use (`~/.claude/sessions/*.json` and the conversation log format), which aren't a public API and may change in any release. It was built against Claude Code 2.1.x; if it breaks after an update, please open an issue.
- **Linux only for now.** It reads process information from `/proc`. macOS support would need another way to do that.
- **Raising terminal windows** is best effort. It finds a window titled with the agent's name, so it can't reach background tabs.

## License

MIT
