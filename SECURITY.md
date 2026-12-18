# Security Policy

## Reporting a vulnerability

Please don't open a public GitHub issue for a security vulnerability.

Instead, email **olmalc@gmail.com** with what you found and, if possible,
steps to reproduce it. We'll acknowledge within a few business days.

## Scope

This is a multi-tenant application — issues involving authentication,
tenant isolation (one client/user accessing another's data), the partner
API's opacity guarantees (formulas, margins, or installer identity leaking
through `/v1/*`), or the formula evaluator's sandboxing are all in scope and
taken seriously.

## Supported versions

This project doesn't yet maintain parallel release branches — fixes land on
the default branch.
