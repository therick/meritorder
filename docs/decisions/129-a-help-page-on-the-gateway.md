# 129. The gateway serves the page its users need, readable without signing in

**Status:** Accepted\
**Related:** [123](123-laptops-sign-in-with-short-tokens.md), [126](126-who-may-sign-in-and-what-keys-may-do.md)

## Context
People who only use the gateway had nothing to read but this repository's docs, which are written for whoever runs it and can't
know a company's address, sign-in or contact. Each company would have had to write its own page and keep it current.

## Decision
- **`GET /help`** is one page, made by the gateway from its configuration: how to start with each tool, what is recorded, what each
  message means, and who to ask. `help` in the configuration holds the company's name, contact and a note of its own.
- **No sign-in.** People need it before they can sign in. So it names no person, model, team or budget. A signed-in browser gets
  the person's own from `/help/me`.
- **HTML, with a print layout for a PDF.** The PDF has no personal part, and shows its date and the page's address.
- **It can't drift.** Tests check that every message it quotes is one the gateway gives, and that its commands exist. What it says
  about stored text is worked out from the teams' settings.
- **Plain text only from the configuration,** escaped, under the console's Content-Security-Policy.

**Rejected:**
- A page inside the console: it needs a sign-in, and JavaScript to show anything.
- PDFs made by the gateway: a browser makes the same one, without a PDF library in the image.
- Free HTML or Markdown from the configuration: a way to put a script or a false sign-in form on the gateway's own address.

## Consequences
Anyone who can reach the gateway can read the company's name, its contact and its note. `help.enabled: false` turns the page off.
