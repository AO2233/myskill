---
name: shot
description: See the screen on a Linux Wayland (GNOME) desktop. `shot` saves a screenshot and prints its path for Read. Use it whenever you need to look at a GUI, an app you launched, a dialog, or what the user is looking at. Use it instead of X tools (import, xdotool, Xephyr, xwd), which don't see the real Wayland desktop.
---

# shot

```
shot              full screen, scaled to 1920 px wide (cheap to read)
shot -w           the focused window
shot -d N         wait N seconds first (e.g. while an app starts)
shot -c X,Y,W,H   a region of the full-resolution screen, unscaled: read small text
shot -r           full resolution
```

Prints the PNG path (under `~/.cache/shot/`, files older than a day are deleted). Read it to see the image.

- Start with `shot`, then `shot -c` on the part you need. Coordinates are full-resolution pixels: scale the ones you
  read off the 1920-wide image by `screen width / 1920`.
- The focused window is usually the user's terminal: for an app you launched, use `shot` or `shot -c`.
- A command that hangs with no output may be waiting on a GUI dialog (polkit, keyring, browser login): `shot` to check,
  then tell the user what it asks.
- Needs `gnome-screenshot` and ImageMagick (`magick`).
