# Security policy

Atlas Mind holds people's notes, accounts, AI access and shares, so a security issue is taken
seriously and fixed first.

## Supported versions

Only the latest release gets security fixes: update to it (an Atlas on 2.2.0 or later updates
from Settings › About). Older releases are not patched.

## Reporting a vulnerability

Please do not open a public issue. Report it privately, either:

- through GitHub: **Security › Report a vulnerability** on
  [Anakior/atlas-mind](https://github.com/Anakior/atlas-mind/security/advisories/new);
- or by mail to **anakior@gmail.com**, with "Atlas security" in the subject.

Say what an attacker can do, on which version, and how to reproduce it. A proof of concept on
your own instance is welcome; please do not test on someone else's Atlas.

You get an answer within a week. Once the fix is released, the advisory credits you, unless you
would rather not be named.

## Scope

In scope: the engine (the server, the MCP tools, the REST API, authentication, access rights,
shares, the git sync) and the viewer it serves.

Out of scope: an instance's host (Fly.io, alwaysdata…), the AI clients that connect to Atlas,
and prompt injection that only works on an AI's own judgement once it has read a note. Atlas
fences outside text and holds suspicious writes for review, but no filter stops every attack:
a way around those guards is still welcome as a report.
