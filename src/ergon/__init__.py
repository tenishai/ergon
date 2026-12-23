"""ergon: run the tenish suite on one machine as supervised processes (docs/design.md §3)."""

# sysexits.h EX_CONFIG. A child or ergon itself exits with it when the configuration is wrong,
# so the cause reads as "fix the config", never as a crash to retry.
EX_CONFIG = 78
