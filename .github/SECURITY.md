# Security policy

## Reporting a vulnerability

Report it privately: open this repository's **Security** tab and choose **Report a vulnerability**. Please do not open a public issue for something that can be exploited.

This is one person's working setup, maintained on a best-effort basis. I read every report; there is no promised response time. Fixes are made in the private working harness and re-exported here, and only the latest export is maintained.

## What counts

The rules and hooks here are guards the agent follows, not a sandbox. The limits that follow from that are documented, and are not vulnerabilities:

- The rules are advisory: an agent can ignore them. Part 8 of the guide states the residual risk and who carries it.
- The guard hooks fail open, and they read transcript details the tool does not document ("Status and caveats" in the README).
- The approval gate reads command text. Its README lists what it does not follow, such as a flag built from a shell variable or placed in a script file.
- The known rough edges in Part 11.3 of the guide.

What I want to hear about privately:

- a way for content the agent reads (a web page, a file, a tool result, another agent's message) to pass the approval gate or stand in for the owner's typed approval;
- a hook or script here that can be made to run a command, or write a file, that it should not;
- anything here that leaks data when used as documented.
