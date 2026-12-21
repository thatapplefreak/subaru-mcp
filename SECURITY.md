# Security

This server can unlock and start a car, so reports are taken seriously.

## Reporting a problem

Please do not open a public issue for a security problem. Use GitHub's private
reporting instead: the repository's **Security** tab, then **Report a
vulnerability**. Include what you did, what happened and what you expected.

Never include a VIN, a MySubaru login, a PIN, a token or a cookie in a report,
an issue or a pull request. Redact logs before pasting them.

## What counts

- Reaching any tool over HTTP without signing in as the allowed GitHub account.
- A sign-in that can be completed to an address that is not on the redirect list. The
  list is the built-in callbacks of Claude, Grok, Grok Bot and Cursor, ChatGPT, Gemini
  and Muse (README, "Clients") plus `SUBARU_MCP_EXTRA_REDIRECT_URIS`. A built-in
  address that turns out to be wrong, or to let one user of a platform receive another
  user's code, counts. The Gemini entry is from operator reports only. Only Claude
  and Grok Bot have been run against the server.
- A secret, the VIN, a token or a cookie appearing in a tool result, an error
  message or a log line.
- A control tool being visible or callable while its flag is off.
- A command being sent to the car more than once for one request, or sent
  after a failed check (preset name, budget, PIN lockout).

## What is out of scope

- The MySubaru service itself, `subarulink`, FastMCP, Tailscale and GitHub.
  Report those to their owners.
- Anything that needs access to the machine the server runs on, or to its
  1Password vault.

## Supported versions

Only the latest commit on `main`.
