# comet's watcher: the one root step

Comet sees what programs do to files through a small bpftrace watcher that
systemd runs as root, only while comet wants it. Installing it is the one step
`install.sh` can't do: you run it yourself, once per computer.

`install.txt` is the install paste and `remove.txt` the removal paste, exactly
as comet's `watch/linux/make-paste.sh` prints them (branch `linux-watch`, at
24562190) and as they were reviewed on Dec 13 2026. Their sha256:

    af3eb83532b8970f9fe6c656be4146ec12deb908bace26ddaa0d540a77014b9e  install.txt
    67889a9dc3d676c9fea54b5debe09db707e8f64b10ea2ee229a2fdd4b19ae8c6  remove.txt

Any change to those bytes needs a new review before anyone runs them.

## Install

Run it over ssh from another computer (`ssh -t you@this-pc`) or at a text
console (Ctrl+Alt+F3), never in a terminal your desktop started: there the
paste refuses, because your own programs could freeze or kill root's part.

1. Check where the session runs. It must show a `session-...scope` line, not
   `user@`:

       /usr/bin/cat /proc/self/cgroup

2. Start a clean shell (the prompt turns into a plain `bash-5.3$`, and arrow
   keys stop editing the line; both are expected):

       exec /usr/bin/env -i HOME="$HOME" TERM="$TERM" /usr/bin/bash --norc --noprofile --noediting

3. Read the paste once and print its checksum. All 64 digits must be the ones
   above; stop if they differ:

       p=$(/usr/bin/cat ~/Projects/catalyst/comet-watcher/install.txt); printf '%s' "$p" | /usr/bin/sha256sum

4. Run what you checked. It asks for your password, checks that its eight
   scripts load (about 30 s), and ends with `comet: installed. ...` or
   `comet: FAILED at ...`:

       eval "$p"

5. `exit` leaves the clean shell.

Then `comet-core doctor` should pass every check.

It needs systemd, a kernel with BTF (`/sys/kernel/btf/vmlinux`) and bpftrace
0.27 or newer. It installs bpftrace itself with pacman when that's all pacman
would install; on another distro install bpftrace first (`install.sh` does).
The paste was written and tested on Arch (Omarchy): on another distro read
what it prints, and expect its checks of `/usr/local/libexec` to be the first
thing to differ.

## Remove

The same four steps with `remove.txt` and its checksum.
