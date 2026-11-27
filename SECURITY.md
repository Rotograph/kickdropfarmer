# Security

## Reporting a problem

Use [Report a vulnerability](https://github.com/Rotograph/kickdropfarmer/security/advisories/new) on the Security tab. The report stays private between you and the maintainer. Please do not open a public issue for it.

Leave your own session token, cookies and webhook URL out of the report. The version number and the steps are enough to start.

This is a one-person project, so there is no fixed response time. Fixes go into the latest release only.

## What counts

The miner holds a Kick session that works like a password, so these matter most:

- a way to read the session token, cookies or the Discord webhook URL through the dashboard, the log or the diagnostics download
- a way past the dashboard password, the Host check or the `X-KDM-Request` check
- a page or a Kick reply that runs script in the dashboard
- a way to reach the sign-in desktop (noVNC) without being logged in

A dashboard without a password that is open to the internet is a setup mistake, not a vulnerability. [Keep the dashboard private](README.md#keep-the-dashboard-private) explains how to avoid it.
