# Backup: super-loop firmware (before FreeRTOS)

The firmware that ran before the FreeRTOS port, kept as a fallback.

- `jason_fw.bin` - the exact binary that was on the board. Restore it with:
  `python flash.py --backup`
- `Core/Src/main.c`, `Core/Src/dht11.c` - its source (the only two files that changed).
  To rebuild it: copy them over `firmware/Core/Src/`, and in `CMakeLists.txt` remove the
  five `${RTOS}/...` source lines.

Both versions speak the same JSON protocol, so the host (Jason on the PC) works with either.
