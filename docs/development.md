# Development with immutable images

## Toolbox

Since the `/usr` partition is immutable development differs from traditional distributions.
You can use `toolbox` to get a container, install the necessary build dependencies and build
inside that container image.

To run the container as non-root you need to create the `/etc/subuid` and
`/etc/subgid` files. See
<https://salsa.debian.org/BengalOS-team/bengalos-recipes/-/work_items/16>
for details.

Then get a development container image:

```sh
toolbox create
```

Once downloaded you can install dependencies, build, etc as you're used to
on mutable systems:

```sh
toolbox enter
sudo apt update
```

This can be used to build a library/programm locally so you can put it into
a sysext (see below) afterwards.

## Sysexts

A sysext is overlayed onto the root filesystem. Create the files you want to overlay
under `/var/lib/extensions` e.g. for an extension to test `ucm` profiles:

```console
/var/lib/extensions/
/var/lib/extensions/ucm
/var/lib/extensions/ucm/usr
/var/lib/extensions/ucm/usr/lib
/var/lib/extensions/ucm/usr/lib/extension-release.d
/var/lib/extensions/ucm/usr/lib/extension-release.d/extension-release.ucm
/var/lib/extensions/ucm/usr/share
/var/lib/extensions/ucm/usr/share/alsa
/var/lib/extensions/ucm/usr/share/alsa/ucm2
/var/lib/extensions/ucm/usr/share/alsa/ucm2/Google
/var/lib/extensions/ucm/usr/share/alsa/ucm2/Google/sargo
/var/lib/extensions/ucm/usr/share/alsa/ucm2/Google/sargo/HiFi.conf
/var/lib/extensions/ucm/usr/share/alsa/ucm2/Google/sargo/sargo.conf
/var/lib/extensions/ucm/usr/share/alsa/ucm2/Google/sargo/VoiceCall.conf
```

The `extension-release.ucm` file describes the extension:

```console
$ cat /var/lib/extensions/ucm/usr/lib/extension-release.d/extension-release.ucm
ID=bengalos
VERSION_ID=0.26.0924.1
SYSEXT_LEVEL=1
```

You can get the matching `VERSION_ID` from `/etc/os-release` on your device.
Afterwards you run:

```sh
SYSTEMD_LOG_LEVEL=debug systemd-sysext refresh
```

to activate the extension. By setting the `VERSION_ID` you made sure that
the extension will only apply to this image version and that it will be
disabled automatically on a newer image. If you don't want that look for
`_any` in the systemd-sysext manpage. If you don't want the extension to
be persistent across reboots put it into `/run/extensions` instead.

### Sysexts of Debian packages

You can make a sysext out of a Debian package via

```sh
TMPDIR=$PWD helpers/build-deb-sysext.py --base-image=BengalOS_0.26.1112.1.usr.raw.xz --packages-dir packages/ --sysext-id=sysext-name --sysext-version=sysext-version
```

Use the versions of the BengalOS usr partition that matches the version you're currently running.

The above builds a systext out of the packages in `packages/` installing missing dependencies that
are not in the base image and puts it into `dest/`. You can use the generated sysext on the target
device by copying the sysext onto the device and activating it:

```sh
scp dist/sysext-name_0.26.1112.1.raw <yourdevice>:
ssh <yourdevice>
run0 mkdir -p /run/extensions/
run0 ln -s $PWD/sysext-name_0.26.1112.1.raw /run/extensions/
run0 systemd-sysext refresh
```

Also linking to `/run/extensions` makes sure the sysext is disabled after reboot. If you
want it to be persistent symlink to `/var/run/extensions/` instead.

Note that the packages are merely unpacked, not installed so e.g. postinst scripts don't run.

## Debug symbols

To debug e.g. a coredump with debug symbols install the dev sysext first

```sh
/usr/lib/systemd/systemd-sysupdate enable-feature dev
/usr/lib/systemd/systemd-sysupdate update <current-version>
```

then set the URL to Debian's debuginfod:

```sh
export DEBUGINFOD_URLS="https://debuginfod.debian.net"
```

from there on `coredumpctl gdb` will fetch the needed symbols. Note that
the symbols of the nightly built packages are
[currently missing](https://salsa.debian.org/BengalOS-team/bengalos-plan/-/work_items/10).
