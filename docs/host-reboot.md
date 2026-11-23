# After a host reboot

The CI guest is the libvirt domain `desktop-ci` on the desktop host, on the libvirt network `desktop-ci` (a private /24), both in the **system** connection (`qemu:///system`). A plain `virsh list` uses the user session and shows nothing.

Set both to autostart (`virsh -c qemu:///system net-autostart desktop-ci` and `autostart desktop-ci`). Without that, a host reboot leaves the guest shut off and every desktop job fails with `desktop-unavailable`.

On boot libvirt starts the network, then the domain. Allow 1-2 minutes after the host is back.

## Checks (read-only), on the desktop host as a user in the `libvirt` group

    virsh -c qemu:///system net-list --all     # desktop-ci: active, Autostart yes
    virsh -c qemu:///system list --all         # desktop-ci: running
    virsh -c qemu:///system dominfo desktop-ci | grep Autostart    # enable

From a caller: the guest answers on its management address, port 22 (the management route `desktop-ci` uses) and `desktop-ci run` starts normally.

## If the guest is down

No root is needed. Run, in this order:

    virsh -c qemu:///system net-start desktop-ci
    virsh -c qemu:///system start desktop-ci

Then wait for the guest to answer. Do not revert a snapshot for this; a snapshot revert is a separate step that needs the owner's approval. Undo: `virsh -c qemu:///system shutdown desktop-ci`, `net-destroy desktop-ci`.

If either autostart shows `no` again (for example after the domain is redefined), set it with the same two `autostart` verbs.
