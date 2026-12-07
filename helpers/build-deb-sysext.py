#!/usr/bin/env python3
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Build a system extension from Debian packages and a downloaded BengalOS image.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile


PHOSH_NIGHTLY_SOURCES = (
    pathlib.Path(__file__).resolve().parents[1] /
    "mkosi.conf.d" / "mkosi.profiles" / "phosh" / "mkosi.pkgmngr" /
    "etc" / "apt" / "sources.list.d" / "phosh-nightly.sources"
)


def map_arch(arch: str) -> str:
    """Debian and mkosi/systemd have different arch names for x86"""
    return {"amd64": "x86-64", "arm64": "arm64"}[arch]


def run(command: list[str], **kwargs) -> subprocess.CompletedProcess:
    print("+", " ".join(str(arg) for arg in command), flush=True)
    return subprocess.run(command, check=True, **kwargs)


def sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def parse_os_release(path: pathlib.Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key] = value.strip().strip('"').strip("'")
    return values


def parse_control_stanza(stanza: str) -> dict[str, str]:
    """TODO: Could python-debian"""
    fields: dict[str, str] = {}
    current: str | None = None
    for line in stanza.splitlines():
        if line.startswith((" ", "\t")):
            if current:
                fields[current] += "\n" + line[1:]
            continue
        if ":" not in line:
            current = None
            continue
        current, value = line.split(":", 1)
        fields[current] = value.strip()
    return fields


def load_base_packages(status_path: pathlib.Path) -> list[dict[str, str]]:
    """Read installed package versions from the dpkg database in the base image."""
    if not status_path.is_file():
        raise RuntimeError(f"Base image is missing its dpkg status database: {status_path}")
    packages: list[dict[str, str]] = []
    for stanza in status_path.read_text(errors="replace").split("\n\n"):
        if not stanza.strip():
            continue
        fields = parse_control_stanza(stanza)
        if fields.get("Status") != "install ok installed":
            continue
        if not all(fields.get(key) for key in ("Package", "Version", "Architecture")):
            raise RuntimeError(f"Incomplete installed package record in {status_path}: {fields!r}")
        packages.append({"name": fields["Package"], "version": fields["Version"],
                         "architecture": fields["Architecture"]})
    if not packages:
        raise RuntimeError(f"No installed Debian packages found in {status_path}")
    return packages


def base_architecture(packages: list[dict[str, str]]) -> str:
    """Determine arch via packages"""
    base_files = [p["architecture"] for p in packages if p["name"] == "base-files"]
    architectures = set(base_files or [p["architecture"] for p in packages
                                       if p["architecture"] != "all"])
    if len(architectures) != 1:
        raise RuntimeError(f"Cannot determine one base image architecture: {sorted(architectures)}")
    architecture = architectures.pop()
    if architecture not in ("amd64", "arm64"):
        raise RuntimeError(f"Unsupported base image architecture: {architecture}")
    return architecture


def deb_field(path: pathlib.Path, field: str) -> str:
    result = subprocess.run(["dpkg-deb", "-f", str(path), field], check=True,
                            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return result.stdout.strip()


def package_info(path: pathlib.Path) -> dict[str, str]:
    return {field.lower(): deb_field(path, field) for field in
            ("Package", "Version", "Architecture", "Section", "Depends", "Pre-Depends", "Provides")}


def create_apt_sources(sources_dir: pathlib.Path, architecture: str) -> None:
    """Create the shared APT source configuration used for resolution and mkosi."""
    if not PHOSH_NIGHTLY_SOURCES.is_file():
        raise RuntimeError(f"Missing Phosh nightly APT source definition: {PHOSH_NIGHTLY_SOURCES}")

    sources_dir.mkdir(parents=True, exist_ok=True)
    (sources_dir / "debian.sources").write_text(f"""Types: deb
URIs: https://deb.debian.org/debian
Suites: forky
Components: main contrib non-free-firmware
Architectures: {architecture}
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg

Types: deb
URIs: https://deb.debian.org/debian
Suites: experimental
Components: main
Architectures: {architecture}
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg
""")

    # The repository's .sources file already embeds its public key in Signed-By.
    # Keep it intact: apt (>= 2.4) supports inline keys, so no keyring extraction
    # or separate Signed-By path is necessary.
    nightly = PHOSH_NIGHTLY_SOURCES.read_text()
    if "Signed-By:\n" not in nightly or "-----BEGIN PGP PUBLIC KEY BLOCK-----" not in nightly:
        raise RuntimeError(f"Phosh nightly source has no embedded Signed-By key: {PHOSH_NIGHTLY_SOURCES}")
    nightly = nightly.replace("Components: main non-free-firmware\n",
                              f"Components: main non-free-firmware\nArchitectures: {architecture}\n")
    (sources_dir / "phosh-nightly.sources").write_text(nightly)


def is_libdevel_section(section: str) -> bool:
    return section.strip().lower().split("/", 1)[0] == "libdevel"


def is_debug_section(section: str) -> bool:
    return section.strip().lower().split("/", 1)[0] == "debug"


def include_input_package(info: dict[str, str], include_dbgsym: bool = False) -> bool:
    section = info.get("section", "")
    return not is_libdevel_section(section) and (include_dbgsym or not is_debug_section(section))


def check_payload_paths(path: pathlib.Path) -> None:
    result = subprocess.run(["dpkg-deb", "--fsys-tarfile", str(path)], check=True,
                            stdout=subprocess.PIPE)
    import io
    import tarfile

    with tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r:*") as archive:
        for member in archive.getmembers():
            name = member.name
            while name.startswith("./"):
                name = name[2:]
            if name in ("", "."):
                continue
            if name.startswith("/") or ".." in pathlib.PurePosixPath(name).parts:
                raise RuntimeError(f"Unsafe path in {path}: {member.name}")
            if name not in ("usr", "opt") and not name.startswith(("usr/", "opt/")):
                raise RuntimeError(
                    f"{path.name} contains {member.name}; system extensions may only provide /usr and /opt"
                )


def apt_options(state: pathlib.Path, architecture: str, sources_dir: pathlib.Path) -> list[str]:
    options = {
        "Dir::State::status": str(state / "status"),
        "Dir::State::lists": str(state / "lists"),
        "Dir::Etc::main": "/dev/null",
        "Dir::Etc::parts": "-",
        "Dir::Etc::sourcelist": "/dev/null",
        "Dir::Etc::sourceparts": str(sources_dir),
        "Dir::Etc::preferences": str(state / "preferences"),
        "Dir::Etc::preferencesparts": "-",
        "Dir::Cache::archives": str(state / "archives"),
        "Dir::Cache::pkgcache": str(state / "pkgcache.bin"),
        "Dir::Cache::srcpkgcache": str(state / "srcpkgcache.bin"),
        "Dir::Log": str(state / "log"),
        "Debug::NoLocking": "1",
        "APT::Architecture": architecture,
        "APT::Architectures": architecture,
        "Acquire::Retries": "3",
    }
    return [f"-o{key}={value}" for key, value in options.items()]


def create_apt_state(state: pathlib.Path, packages: list[dict[str, str]],
                     input_packages: list[dict[str, str]]) -> None:
    for directory in ("lists/partial", "archives/partial", "log"):
        (state / directory).mkdir(parents=True, exist_ok=True)

    status = []
    input_names = {package["package"] for package in input_packages}
    pins = []
    for package in packages:
        status.append("\n".join((
            f"Package: {package['name']}",
            "Status: install ok installed",
            f"Version: {package['version']}",
            f"Architecture: {package['architecture']}",
        )))
        if package["name"] not in input_names:
            pins.append("\n".join((
                f"Package: {package['name']}",
                f"Pin: version {package['version']}",
                "Pin-Priority: 1001",
                "",
                f"Package: {package['name']}",
                "Pin: version *",
                "Pin-Priority: -1",
            )))

    (state / "status").write_text("\n\n".join(status) + "\n")
    (state / "preferences").write_text("\n\n".join(pins) + "\n")


def control_field(control: str, field: str) -> str:
    lines = control.splitlines()
    for index, line in enumerate(lines):
        if line.startswith(f"{field}:"):
            value = line.split(":", 1)[1].strip()
            continuation = []
            for next_line in lines[index + 1:]:
                if not next_line.startswith((" ", "\t")):
                    break
                continuation.append(next_line)
            return "\n".join([value, *continuation]) if continuation else value
    return ""


def populate_apt_status_metadata(state: pathlib.Path, packages: list[dict[str, str]],
                                 options: list[str]) -> None:
    """Copy Provides/Multi-Arch metadata into the synthetic installed status."""
    records = []
    for package in packages:
        record = [
            f"Package: {package['name']}",
            "Status: install ok installed",
            f"Version: {package['version']}",
            f"Architecture: {package['architecture']}",
        ]
        result = subprocess.run(
            ["apt-cache", *options, "show", f"{package['name']}={package['version']}"],
            check=False, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        if result.returncode == 0 and result.stdout:
            for field in ("Provides", "Multi-Arch"):
                value = control_field(result.stdout, field)
                if value:
                    record.append(f"{field}: {value}")
        records.append("\n".join(record))
    (state / "status").write_text("\n\n".join(records) + "\n")


def link_factory_dpkg_database(base: pathlib.Path) -> None:
    """Expose the immutable image's factory dpkg database at /var/lib/dpkg."""
    factory_dpkg = base / "usr/share/factory/var/lib/dpkg"
    if not (factory_dpkg / "status").is_file():
        raise RuntimeError(
            "Base image is missing /usr/share/factory/var/lib/dpkg/status"
        )
    dpkg_state = base / "var/lib/dpkg"
    dpkg_state.parent.mkdir(parents=True, exist_ok=True)
    if dpkg_state.exists() or dpkg_state.is_symlink():
        raise RuntimeError(f"Refusing to replace existing dpkg state path: {dpkg_state}")
    dpkg_state.symlink_to("../../usr/share/factory/var/lib/dpkg")


def extract_deb(path: pathlib.Path, destination: pathlib.Path) -> None:
    check_payload_paths(path)
    control = subprocess.run(["dpkg-deb", "--ctrl-tarfile", str(path)], check=True,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    import io
    import tarfile

    with tarfile.open(fileobj=io.BytesIO(control.stdout), mode="r:*") as archive:
        scripts = [member.name for member in archive.getmembers()
                   if pathlib.PurePosixPath(member.name).name in
                   ("preinst", "postinst", "prerm", "postrm", "triggers")]
    if scripts:
        print(f"WARNING: {path.name} has maintainer scripts/triggers {scripts}; "
              "they are not executed for a sysext", file=sys.stderr)
    run(["dpkg-deb", "--extract", str(path), str(destination)])


def build_mkosi(base: pathlib.Path, overlay: pathlib.Path, work: pathlib.Path,
                output: pathlib.Path, extension_name: str, version: str,
                architecture: str, apt_sources_dir: pathlib.Path) -> pathlib.Path:
    config = work / "mkosi"
    config.mkdir()
    mkosi_arch = map_arch(architecture)
    (config / "mkosi.conf").write_text(f"""[Build]
ToolsTree=no
SandboxTrees={apt_sources_dir}:/etc/apt/sources.list.d

[Distribution]
Distribution=debian
Release=forky
Architecture={mkosi_arch}

[Output]
Format=sysext
Output={extension_name}
OutputDirectory={output}
ImageId={extension_name.rsplit('_', 1)[0]}
ImageVersion={version}
Overlay=yes
CompressOutput=no

[Content]
BaseTrees={base}
ExtraTrees={overlay}:/
WithRecommends=false
WithDocs=false

[Validation]
Verity=hash
""")
    run(["mkosi", "-C", str(config), "--force", "build"])
    image = output / f"{extension_name}.raw"
    if not image.is_file():
        raise RuntimeError(f"mkosi succeeded but did not produce {image}")
    return image


def image_version_from_filename(path: pathlib.Path) -> tuple[str, bool]:
    match = re.fullmatch(r"BengalOS_(.+)\.usr\.raw(\.xz)?", path.name)
    if not match:
        raise ValueError("Base image filename must have the form BengalOS_<version>.usr.raw[.xz]")
    version = match.group(1)
    compressed = match.group(2)
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version):
        raise ValueError(f"Unsupported BengalOS image version in filename: {version}")
    return (version, compressed is not None)


def validate_sysext_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        raise ValueError(f"Invalid system extension ID: {value!r}")
    return value


def safe_sysext_version(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "-", value)[:40]
    if not safe:
        raise ValueError("System extension version must not be empty")
    return safe


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-image", required=True, type=pathlib.Path,
                        help="Downloaded BengalOS_<version>.usr.raw.xz base image")
    parser.add_argument("--packages-dir", required=True, type=pathlib.Path,
                        help="Directory containing Debian .deb artifacts")
    parser.add_argument("--sysext-id", required=True, help="System extension ID")
    parser.add_argument("--sysext-version", required=True,
                        help="System extension version (for example, the source commit)")
    parser.add_argument("--output-dir", type=pathlib.Path, default=pathlib.Path("dist"))
    parser.add_argument("--work-dir", type=pathlib.Path,
                        help="Working directory; retained after the build")
    parser.add_argument("--no-cleanup", action="store_true",
                        help="Keep the automatically created working directory for debugging")
    parser.add_argument("--include-dbgsym", action="store_true",
                        help="Include debug-symbol packages from the input directory")
    args = parser.parse_args()

    try:
        sysext_id = validate_sysext_id(args.sysext_id)
        sysext_version = safe_sysext_version(args.sysext_version)
        if not args.base_image.is_file():
            raise RuntimeError(f"Base image does not exist: {args.base_image}")
        image_version, compressed = image_version_from_filename(args.base_image)
    except (OSError, ValueError, RuntimeError) as error:
        parser.error(str(error))

    if not args.packages_dir.is_dir():
        parser.error(f"Package directory does not exist: {args.packages_dir}")
    debs = sorted(args.packages_dir.rglob("*.deb"))
    if not debs:
        parser.error(f"No .deb files found in {args.packages_dir}")

    args.output_dir.mkdir(parents=True, exist_ok=True)
    temporary = args.work_dir is None and not args.no_cleanup
    work_context = tempfile.TemporaryDirectory(prefix="bengalos-deb-sysext-") if temporary else None
    if args.work_dir:
        work = args.work_dir.resolve()
    elif args.no_cleanup:
        work = pathlib.Path(tempfile.mkdtemp(prefix="bengalos-deb-sysext-"))
    else:
        assert work_context is not None
        work = pathlib.Path(work_context.name)
    print(f"Working directory: {work}", flush=True)
    work.mkdir(parents=True, exist_ok=True)

    try:
        base = work / "base"
        base.mkdir(exist_ok=True)
        (base / "usr").mkdir(exist_ok=True)
        usr_raw = work / "BengalOS.usr.raw"
        if compressed:
            with usr_raw.open("wb") as output_file:
                run(["xz", "--decompress", "--force", "--keep", "--stdout",
                     str(args.base_image.resolve())], stdout=output_file)
        else:
            os.symlink(args.base_image.resolve(), usr_raw)
        run(["fsck.erofs", f"--extract={base / 'usr'}", str(usr_raw)])

        os_release_path = base / "usr" / "lib" / "os-release"
        if not os_release_path.is_file():
            raise RuntimeError("Base image is missing /usr/lib/os-release")
        os_release = parse_os_release(os_release_path)
        if os_release.get("ID") != "bengalos":
            raise RuntimeError(f"Expected ID=bengalos in os-release, got {os_release.get('ID')!r}")
        if os_release.get("VERSION_ID") != image_version:
            raise RuntimeError(
                f"Base image filename version {image_version} does not match "
                f"os-release VERSION_ID {os_release.get('VERSION_ID')!r}"
            )
        device = os_release.get("VARIANT_ID")
        if not device:
            raise RuntimeError("Base image os-release has no VARIANT_ID")
        # We don't set a SYSEXT_LEVEL yet
        # if not os_release.get("SYSEXT_LEVEL"):
        #    print("WARNING: base image has no SYSEXT_LEVEL; runtime compatibility is only "
        #          "checked by VERSION_ID and architecture", file=sys.stderr)

        (base / "etc").mkdir(exist_ok=True)
        os_release_link = base / "etc" / "os-release"
        if not os_release_link.exists() and not os_release_link.is_symlink():
            os_release_link.symlink_to("../usr/lib/os-release")

        # dpkg db are factory files in /usr, link to /var
        link_factory_dpkg_database(base)
        packages = load_base_packages(base / "usr/share/factory/var/lib/dpkg/status")
        architecture = base_architecture(packages)

        extension_packages = []
        selected_debs = []
        seen_packages: dict[tuple[str, str], tuple[str, str]] = {}
        for deb in debs:
            info = package_info(deb)
            # We skip libdevel and debug packages by default:
            if not include_input_package(info, args.include_dbgsym):
                if is_libdevel_section(info.get("section", "")):
                    reason = "libdevel section"
                else:
                    reason = "debug section (use --include-dbgsym to include it)"
                print(f"Skipping {deb.name}: package section is {reason}")
                continue
            if info["architecture"] not in (architecture, "all"):
                print(f"Skipping {deb.name}: architecture {info['architecture']} != {architecture}")
                continue
            key = (info["package"], info["architecture"])
            digest = hashlib.sha256(deb.read_bytes()).hexdigest()
            if key in seen_packages:
                old_version, old_digest = seen_packages[key]
                if old_version == info["version"] and old_digest == digest:
                    continue
                raise RuntimeError(f"Multiple artifacts supplied for {key[0]} ({key[1]})")
            seen_packages[key] = (info["version"], digest)
            check_payload_paths(deb)
            extension_packages.append(info)
            selected_debs.append(deb)
        if not selected_debs:
            raise RuntimeError(f"No packages for {architecture} in {args.packages_dir}")

        apt_state = work / "apt"
        create_apt_state(apt_state, packages, extension_packages)
        apt_sources_dir = work / "apt-sources.d"
        create_apt_sources(apt_sources_dir, architecture)
        options = apt_options(apt_state, architecture, apt_sources_dir)
        run(["apt-get", *options, "update"])
        populate_apt_status_metadata(apt_state, packages, options)
        run(["apt-get", *options, "--yes", "--allow-downgrades", "--download-only",
             "--no-install-recommends", "--reinstall", "--no-remove", "install",
             *[str(path.resolve()) for path in selected_debs]])

        overlay = work / "overlay"
        overlay.mkdir(exist_ok=True)
        downloaded_debs = sorted((apt_state / "archives").glob("*.deb"))
        # Extract newly required runtime dependencies first, then the input packages.
        for deb in downloaded_debs:
            extract_deb(deb, overlay)
        for deb in selected_debs:
            extract_deb(deb, overlay)

        extension_name = f"{sysext_id}_{image_version}"
        release_dir = overlay / "usr/lib/extension-release.d"
        release_dir.mkdir(parents=True, exist_ok=True)
        release_file = release_dir / f"extension-release.{extension_name}"
        release_fields = [
            "ID=bengalos",
            f"VERSION_ID={image_version}",
            f"ARCHITECTURE={map_arch(architecture)}",
        ]
        if os_release.get("SYSEXT_LEVEL"):
            release_fields.append(f"SYSEXT_LEVEL={os_release['SYSEXT_LEVEL']}")
        release_fields.extend((
            f"SYSEXT_ID={sysext_id}",
            f"SYSEXT_VERSION_ID={sysext_version}",
            "EXTENSION_RELOAD_MANAGER=1",
        ))
        release_file.write_text("\n".join(release_fields) + "\n")

        # We reuse the apt configuration created above
        image = build_mkosi(base, overlay, work, args.output_dir.resolve(),
                            extension_name, sysext_version, architecture, apt_sources_dir)
        manifest_info = {
            "image": image.name,
            "base_image": args.base_image.name,
            "base_image_sha256": sha256_file(args.base_image),
            "base_image_version": image_version,
            "sysext_id": sysext_id,
            "sysext_version": sysext_version,
            "sysext_sha256": sha256_file(image),
            "architecture": architecture,
            "device": device,
            "variant_id": os_release.get("VARIANT_ID"),
            "sysext_level": os_release.get("SYSEXT_LEVEL"),
            "packages": [{"name": p["package"], "version": p["version"],
                          "architecture": p["architecture"]} for p in extension_packages],
        }
        (args.output_dir / f"{extension_name}.build-info.json").write_text(
            json.dumps(manifest_info, indent=2) + "\n"
        )
        print(f"Built {image}")
        return 0
    finally:
        if work_context:
            work_context.cleanup()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)
