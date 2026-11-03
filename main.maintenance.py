# Minimal "maintenance" main.py: deliberately does nothing.
#
# Upload as /main.py together with boot.maintenance.py as /boot.py. Its only job is
# to replace the old main.py so that neither the flat install nor the package
# starts timers, watchdog, mqtt or measurements. The device just sits in the
# REPL, reachable over WebREPL (started by boot.py).

print("MIGRATE-MAIN: nothing started - device idle, reachable via WebREPL")
