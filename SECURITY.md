# Security Policy

## Supported versions

Evora is alpha software. Security fixes are provided for the latest minor release only.

| Version | Supported |
|---------|-----------|
| 0.4.x   | Yes       |
| < 0.4   | No        |

## Reporting a vulnerability

**Please do not open a public issue for security problems.**

Report privately through GitHub:

1. Go to the repository's **Security** tab.
2. Choose **Report a vulnerability** (private vulnerability reporting).

Include, where you can:

- The affected version and broker (Redis Streams, RabbitMQ, Memory)
- A description of the issue and its impact
- Steps or a minimal example to reproduce it

## What to expect

- Acknowledgement within a few days. Evora is maintained by one person, so please be patient.
- An assessment and, for confirmed issues, a fix in a new release and a published advisory.
- Credit in the advisory if you want it.

## Scope notes

Evora processes messages that arrive through your broker. Things worth reporting include
deserialization or validation bypasses, idempotency or DLQ handling that exposes or loses data,
and unsafe handling of credentials in the library or its examples. Misconfigured brokers
(open Redis or RabbitMQ without authentication, default credentials) are outside the library's
control; see the deployment notes in the documentation.
