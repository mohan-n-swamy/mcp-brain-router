# 2026 Multi-Provider Agent Routing Research

## 1. HTTP Completion Proxies vs Agentic CLI Subscription Routing

In 2026, HTTP proxy routers such as LiteLLM and OpenRouter route raw chat-completion API calls on per-token billing. By contrast, production CLI coding engineers hold flat-rate subscriptions across Claude Max, Gemini Ultra, and SuperGrok alongside zero-cost local models (`apple-fm` on Apple Silicon and `gpt-oss:20b` via Ollama). `mcp-brain-router` routes *self-contained agentic turns* across those installed CLIs and local runtimes by semantic role (`thinker`, `adversary`, `coder`, `processor`, `writer`, `explorer`, `qa`, `simple`).

## 2. Key 2026 Design Improvements

- **Cross-Provider Adversarial Review (`A28`):** Single-family self-critique shares correlated blind spots; skipping the caller's own provider on `role=adversary` catches real structural flaws.
- **300-Second Health & Quota Ping Cache:** Avoids burning 30-second timeouts repeatedly when one subscription window hits its 5-hour cap.
- **One-Shot Context Diet:** Running worker CLIs inside an isolated temporary directory without heavy IDE plugins cuts per-call prompt overhead by ~60%.
