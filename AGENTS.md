# AGENTS.md

## Guidelines

!Very important!
Whenever doing any work and there is a decision to be made, ASK THE USER! In particular when you are deciding
on user experience.

Do not make a new branch unless explicitly requested.


## Typing

To the best of the ability:

- typing.Any should be avoided
- typing.cast() should be avoided
- $ type:ignore or similar comments should be avoided

## Backwards Compatibility

!Important! No Backwards Compatibility needs to be supported unless explicitly requested.

## Architecture

Store architecture and decision in `ARCHITECTURE.md`.

## Release maintenance

Follow the checklist in [MAINTENANCE.md](MAINTENANCE.md)
before each release and when upgrading Pydantic AI or its provider SDKs.
