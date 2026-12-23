#!/bin/sh
# GDK_BACKEND=x11: the guest also runs an autologin GNOME/Wayland console under
# the same uid, so GNOME's compositor socket sits in the shared XDG_RUNTIME_DIR.
# Without this GTK probes Wayland first and never falls back to the xorgxrdp
# X display, leaving the xrdp session with no window manager, panel or desktop.
if test -r /etc/profile; then
  . /etc/profile
fi
if test -r ~/.profile; then
  # shellcheck disable=SC1090
  . ~/.profile
fi
# shellcheck disable=SC2155
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
# Serialize desktop creation, including when sesman has lost its session table.
# Normal reconnects do not run startwm. Never create a replacement beside a live
# desktop: that would strand applications and lock shared browser profiles.
exec 9>"$XDG_RUNTIME_DIR/malrunar-desktop.lock"
flock -n 9 || exit 1
if pgrep -u "$(id -u)" -x xfce4-session >/dev/null; then
  logger -t malrunar-desktop 'Existing desktop is still running; refusing a duplicate session.'
  exit 1
fi
# Keep desktop services separate from the console bus. The guard above enforces
# one desktop; a private bus must never be used to bypass an existing session.
unset DBUS_SESSION_BUS_ADDRESS SESSION_MANAGER
export XDG_CONFIG_DIRS=/etc/xdg
export XDG_DATA_DIRS=/usr/local/share:/usr/share
export GDK_BACKEND=x11
unset WAYLAND_DISPLAY
/opt/malrunar/call-guest-tools/endpoint/xrdp-audio-tune &
exec dbus-run-session -- startxfce4
