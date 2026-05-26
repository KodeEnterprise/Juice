# Juice 🧃

## AI coding agent — right in your browser.

---

Point Juice at any project folder, tell it what to do, and it reads, writes, edits, searches, and runs code for you. Think of it as having a senior developer sitting next to you — one who can take a high-level request and run with it.

---

## What you can ask it

- *"Build me a todo app with a clean UI"*
- *"Add error handling to my API routes"*
- *"Debug why my tests are failing"*
- *"Refactor this file to use async/await"*
- *"Explain how this codebase is structured"*
- *"Set up a React + Vite project from scratch"*
- *"Search my whole project for deprecated API calls"*

Juice works autonomously — it reads files, writes code, runs commands, and iterates until the job is done. You just watch it go.

---

## Getting started

### You'll need

- **Python 3.13+**
- An **OpenRouter API key** — get one free at [openrouter.ai/keys](https://openrouter.ai/keys) ($1 credit to start)

### 1. Install

```bash
git clone https://github.com/yourusername/juice.git
cd juice
pip3 install flask requests beautifulsoup4
```

### 2. Run

```bash
python3 juice.py
```

You'll see:
```
  JUICE — AI Coding Agent
  Server running at http://localhost:5000
```

### 3. Open your browser

Go to **http://localhost:5000**. You'll see a setup screen with three fields:

| Field | What to put |
|-------|------------|
| **Working directory** | Path to your project folder (click *validate* to check it) |
| **OpenRouter API key** | Your key from openrouter.ai |
| **Model ID** | e.g. `anthropic/claude-sonnet-4-6` or any model from [openrouter.ai/models](https://openrouter.ai/models) |

### 4. Start a session

Click **start session**. A chat interface opens. Type what you need and hit Enter. Juice streams its responses live — you'll see text appear and tool calls execute in real time.

---

## Tips

- **@filename** — Type `@` followed by a file path to reference a file. Juice will read it for context. Autocomplete shows you available files in your project.
- **Paste a URL** — Juice fetches the page and uses it as context.
- **Conversations auto-save** — you can reload them from the sidebar. Sessions persist between restarts.
- **New session** — Click "new session" in the sidebar to start fresh.
- **Watch the terminal** — all tool calls and results are logged there too.
- **Enter** to send · **Shift+Enter** for a newline.

---

## How it works (briefly)

Juice runs a local web server (`juice.py`) that presents a chat UI and communicates with an LLM (via OpenRouter). The LLM has access to six tools — read, write, edit, list files, run shell commands, and search code — which it uses to fulfill your requests. Everything runs on your machine. Your code never leaves your computer.

---

## Dependencies

| Package | Why |
|---------|-----|
| `flask` | Web server for the UI and API |
| `requests` | Talks to OpenRouter and fetches URLs |
| `beautifulsoup4` | Extracts text from URLs you paste |

---

## NOTE
This project is still in alpha and may contain bugs or unexpected behavior.

We highly encourage community feedback and contributions to improve the project.

Use at your own risk.
## License

GNU Affero General Public License v3.0 (AGPLv3)

