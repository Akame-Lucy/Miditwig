# Security

## Supported versions

Only the latest release receives security fixes.

## Report a vulnerability

Please report security problems privately. On the
[Miditwig repository](https://github.com/Akame-Lucy/Miditwig), open the
**Security** tab and select **Report a vulnerability**.

Please don't open a public issue for a security problem.

Include your Miditwig version, Linux distribution, installation method,
steps to reproduce the problem and what an attacker could do. Remove
passwords, tokens and other private information from any examples.

## What to report

- Keystrokes or mouse actions that a user didn't map.
- Unexpected command execution through a configuration file.
- Problems with `/dev/uinput` permissions or the udev rule.
- Anything that runs without the user's mapping or consent.

Miditwig can run shell commands by design. Check commands and macros before
using someone else's configuration. Device profiles describe controls and
their layout only. They must never contain executable actions.

If you're unsure whether a bug is a security problem, report it privately.
