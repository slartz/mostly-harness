# [Project Name] — Security

## Universal Defaults
These apply to every project unless explicitly overridden:

### Network
- Any local listener — services, dev servers, test harnesses, previews — binds to 127.0.0.1 with an explicit host argument. Never 0.0.0.0, never the bare default (`python3 -m http.server` and Node's `listen(port)` default to all interfaces). Stop it when done. Beyond loopback requires explicit per-instance approval
- Use HTTPS for all external communications

### Secrets
- No secrets in cleartext, in shell history or in an exported variable — keep them in the OS credential store and read them inline; a gitignored `.env` only where the project's tooling requires one
- No credentials, API keys, or tokens committed to git
- If a `.env` is used, provide `.env.example` with placeholder values, never real secrets
- If a secret is accidentally committed, rotate it immediately — git history is forever

### Data
- SQL: use parameterized queries, never string concatenation
- Web: sanitize all user-provided content before rendering
- File operations: validate paths, prevent directory traversal
- Input validation at all system boundaries (user input, external APIs)

### Dependencies
- Pin dependency versions
- Check for known vulnerabilities before adding new dependencies
- Prefer well-maintained, widely-used libraries

### Files & Permissions
- Don't create world-readable files for sensitive data
- Use appropriate file permissions (600 for secrets, 644 for config)
- Temp files with sensitive data should be cleaned up

## Project-Specific Security
[Additional security rules for this specific project]
