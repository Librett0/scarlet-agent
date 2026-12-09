# This machine (rules for Scarlet's coding agent)
- The model you run on shares this computer's RAM and video memory: one heavy command at a time, and cap heavy
  builds or test runs, for example `systemd-run --user --scope -p MemoryMax=7G -p MemorySwapMax=0 --quiet <command>`
  where systemd is available.
- No sudo (it needs a password). Never stop processes by name (pkill/killall): only by a PID you started.
- Git: never commit, push, merge or switch branches unless the task says so. Never add AI attribution (co-author
  trailers, "generated with" footers) to commits, pull requests or comments.
- Do not touch the desktop session's settings (~/.config of the desktop environment) or other programs' settings.
- Install tools per user (pip --user, a virtual environment, ~/.local), never system-wide.
