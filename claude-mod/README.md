# Pierside for Claude Code

A Claude Code mod that shows Pierside's AI access questions above Claude Code's prompt, so you can answer them without switching to Pierside's window. It works in the terminal, in VS Code's Claude panel and in the desktop app.

Install, at the prompt of a Claude Code terminal session:

```
/plugin install pierside --marketplace Hemi131/Pierside
```

Answer `y` to add the marketplace, then choose user scope. From a shell: `claude plugin install pierside --marketplace Hemi131/Pierside`.

What it answers, what stays in Pierside, and how it finds Pierside: see [AI access → Answering in Claude Code](../docs/ai-access.md#answering-in-claude-code).

Rules the code keeps: only a press of yours answers (the mod gives the assistant no tool or command that answers); it gives only short-lived answers; Pierside's key stays in the mod's memory.
