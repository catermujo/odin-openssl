#!/usr/bin/env python3
"""Build OpenSSL native libraries for odin-openssl."""

from __future__ import annotations

import argparse
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

OPENSSL_REF = "openssl-3.6.2"
OPENSSL_REMOTE = "https://github.com/openssl/openssl.git"
OPENSSL_DIR = "openssl"

DARWIN_LIBCRYPTO_ID = "@rpath/libcrypto.3.dylib"
DARWIN_LIBSSL_ID = "@rpath/libssl.3.dylib"

DEFAULT_ANDROID_SDK = Path("/Volumes/gamedev/android/sdk")
DEFAULT_ANDROID_API = "34"
DEFAULT_IOS_MIN_OS = "18.0"


def format_cmd(cmd: list[str], cwd: Path | None = None) -> str:
    rendered = " ".join(shlex.quote(part) for part in cmd)
    if cwd is not None:
        return f"(cd {shlex.quote(str(cwd))} && {rendered})"
    return rendered


def run_cmd(
    cmd: list[str],
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    capture: bool = False,
    dry_run: bool = False,
) -> subprocess.CompletedProcess[str]:
    if dry_run:
        print(f"[dry-run] {format_cmd(cmd, cwd=cwd)}")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    try:
        return subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            check=True,
            text=True,
            capture_output=capture,
        )
    except FileNotFoundError as exc:
        raise SystemExit(f"Required executable not found: {cmd[0]}") from exc
    except subprocess.CalledProcessError as exc:
        details = ""
        if capture:
            stderr = (exc.stderr or "").strip()
            stdout = (exc.stdout or "").strip()
            details = f"\n{stderr or stdout}" if (stderr or stdout) else ""
        raise SystemExit(f"Command failed ({exc.returncode}): {format_cmd(cmd, cwd=cwd)}{details}") from exc


def detect_os() -> str:
    system = platform.system().lower()
    if system == "darwin":
        return "darwin"
    if system == "linux":
        return "linux"
    if system == "windows":
        return "windows"
    raise SystemExit(f"Unsupported host OS: {platform.system()}")


def normalize_arch(raw_arch: str, host_os: str, target: str) -> str:
    arch = raw_arch.strip().lower()
    if arch in {"x86_64", "amd64", "x64"}:
        return "x64"
    if arch in {"aarch64", "arm64", "arm64-v8a"}:
        return "arm64"
    if target == "host" and host_os == "windows" and arch == "x86":
        return "x64"
    raise SystemExit(f"Unsupported architecture for {target}: {raw_arch}")


def resolve_arch(host_os: str, target: str, arch_override: str | None) -> str:
    if target == "host":
        if arch_override:
            return normalize_arch(arch_override, host_os, target)
        if host_os == "windows":
            raw = os.environ.get("VSCMD_ARG_TGT_ARCH") or os.environ.get("PROCESSOR_ARCHITECTURE") or platform.machine()
        else:
            raw = platform.machine()
        return normalize_arch(raw, host_os, target)

    arch = normalize_arch(arch_override, host_os, target) if arch_override else "arm64"
    if target == "ios" and arch != "arm64":
        raise SystemExit(f"iOS target supports arm64 only (got --arch {arch_override})")
    if arch not in {"arm64", "x64"}:
        raise SystemExit(f"Unsupported architecture for {target}: {arch}")
    return arch


def resolve_mode(target: str, mode_override: str | None) -> str:
    if target in {"ios", "iossim"}:
        mode = mode_override or "static"
        if mode != "static":
            raise SystemExit(f"Target {target} supports static linkage only (got --mode {mode})")
        return mode
    return mode_override or "all"


def output_platform_dir(host_os: str, target: str, arch: str) -> str:
    if target == "host":
        return f"{host_os}_{arch}"
    return f"{target}_{arch}"


def version_sort_key(name: str) -> tuple[int, ...]:
    parts = [int(token) for token in re.findall(r"\d+", name)]
    return tuple(parts) if parts else (0,)


def resolve_android_sdk() -> Path | None:
    for var in ("ODIN_ANDROID_SDK", "ANDROID_SDK_ROOT", "ANDROID_HOME"):
        value = os.environ.get(var)
        if value:
            candidate = Path(value).expanduser()
            if candidate.is_dir():
                return candidate
    if DEFAULT_ANDROID_SDK.is_dir():
        return DEFAULT_ANDROID_SDK
    return None


def resolve_android_ndk(dry_run: bool) -> tuple[Path, Path]:
    ndk: Path | None = None
    for var in ("ODIN_ANDROID_NDK", "ANDROID_NDK_HOME", "ANDROID_NDK_ROOT"):
        value = os.environ.get(var)
        if value:
            candidate = Path(value).expanduser()
            if candidate.is_dir():
                ndk = candidate
                break

    if ndk is None:
        sdk = resolve_android_sdk()
        if sdk is not None:
            ndk_root = sdk / "ndk"
            if ndk_root.is_dir():
                candidates = [p for p in ndk_root.iterdir() if p.is_dir()]
                if candidates:
                    ndk = max(candidates, key=lambda p: version_sort_key(p.name))

    if ndk is None:
        if dry_run:
            fake_ndk = Path("<ANDROID_NDK>")
            return fake_ndk, fake_ndk / "toolchains" / "llvm" / "prebuilt" / "<host>" / "bin"
        raise SystemExit(
            "Android NDK not found. Set ODIN_ANDROID_NDK, ANDROID_NDK_HOME, ANDROID_NDK_ROOT, "
            "or install an NDK under ODIN_ANDROID_SDK/ANDROID_SDK_ROOT/ANDROID_HOME."
        )

    prebuilt_bins = sorted(p for p in (ndk / "toolchains" / "llvm" / "prebuilt").glob("*/bin") if p.is_dir())
    if not prebuilt_bins:
        if dry_run:
            return ndk, ndk / "toolchains" / "llvm" / "prebuilt" / "<host>" / "bin"
        raise SystemExit(f"Android NDK LLVM prebuilt bin directory not found under {ndk}")

    return ndk, prebuilt_bins[0]


def git_stdout(repo_dir: Path, *args: str) -> str:
    result = run_cmd(["git", "-C", str(repo_dir), *args], capture=True)
    return result.stdout.strip()


def ensure_tool(name: str, dry_run: bool) -> None:
    if dry_run:
        print(f"[dry-run] check tool: {name}")
        return
    if shutil.which(name) is None:
        raise SystemExit(f"Required executable not found: {name}")


def ensure_upstream_source(source_dir: Path, remote: str, ref: str, dry_run: bool) -> None:
    if source_dir.exists():
        if not (source_dir / ".git").exists():
            raise SystemExit(f"Upstream source directory exists but is not a git repository: {source_dir}")
        if dry_run:
            print(f"[dry-run] ensure {source_dir} is at {ref}")
            return

        head = git_stdout(source_dir, "rev-parse", "HEAD")
        ref_check = subprocess.run(
            ["git", "-C", str(source_dir), "rev-parse", "--verify", f"{ref}^{{commit}}"],
            check=False,
            text=True,
            capture_output=True,
        )
        if ref_check.returncode == 0 and ref_check.stdout.strip() == head:
            return

        print(f"Updating {source_dir.name} to {ref}...")
        run_cmd(["git", "-C", str(source_dir), "reset", "--hard", "HEAD"])
        run_cmd(["git", "-C", str(source_dir), "clean", "-fdx"])
        if ref_check.returncode == 0:
            run_cmd(["git", "-C", str(source_dir), "checkout", "--detach", ref])
        else:
            run_cmd(["git", "-C", str(source_dir), "fetch", "--depth=1", "origin", ref])
            run_cmd(["git", "-C", str(source_dir), "checkout", "--detach", "FETCH_HEAD"])
        return

    print(f"Cloning {remote} into {source_dir}...")
    run_cmd(["git", "clone", "--depth=1", remote, str(source_dir)], dry_run=dry_run)
    run_cmd(["git", "-C", str(source_dir), "fetch", "--depth=1", "origin", ref], dry_run=dry_run)
    run_cmd(["git", "-C", str(source_dir), "checkout", "--detach", "FETCH_HEAD"], dry_run=dry_run)


def reset_checkout(source_dir: Path, dry_run: bool) -> None:
    run_cmd(["git", "-C", str(source_dir), "reset", "--hard", "HEAD"], dry_run=dry_run)
    run_cmd(["git", "-C", str(source_dir), "clean", "-fdx"], dry_run=dry_run)


def expected_artifacts(output_dir: Path, host_os: str, target: str, arch: str, mode: str) -> list[Path]:
    modes = ("shared", "static") if mode == "all" else (mode,)
    files: list[Path] = []
    for item in modes:
        if target == "android":
            if item == "shared":
                files.extend([output_dir / "libssl.so", output_dir / "libcrypto.so"])
            else:
                files.extend([output_dir / "libssl.android.a", output_dir / "libcrypto.android.a"])
        elif target == "ios":
            files.extend([output_dir / "libssl.ios.a", output_dir / "libcrypto.ios.a"])
        elif target == "iossim":
            files.extend([output_dir / "libssl.iossim.a", output_dir / "libcrypto.iossim.a"])
        elif host_os == "darwin":
            if item == "shared":
                files.extend([output_dir / "libssl.3.dylib", output_dir / "libcrypto.3.dylib"])
            else:
                files.extend([output_dir / "libssl.darwin.a", output_dir / "libcrypto.darwin.a"])
        elif host_os == "linux":
            if item == "shared":
                files.extend([output_dir / "libssl.so.3", output_dir / "libcrypto.so.3"])
            else:
                files.extend([output_dir / "libssl.linux.a", output_dir / "libcrypto.linux.a"])
        elif host_os == "windows":
            if item == "shared":
                files.extend(
                    [
                        output_dir / "libssl.lib",
                        output_dir / "libcrypto.lib",
                        output_dir / f"libssl-3-{arch}.dll",
                        output_dir / f"libcrypto-3-{arch}.dll",
                    ]
                )
            else:
                files.extend([output_dir / "libssl_static.lib", output_dir / "libcrypto_static.lib"])
    return files


def artifact_copies(
    source_dir: Path,
    output_dir: Path,
    host_os: str,
    target: str,
    arch: str,
    mode: str,
) -> list[tuple[Path, Path]]:
    if target == "android":
        if mode == "shared":
            return [
                (source_dir / "libssl.so", output_dir / "libssl.so"),
                (source_dir / "libcrypto.so", output_dir / "libcrypto.so"),
            ]
        return [
            (source_dir / "libssl.a", output_dir / "libssl.android.a"),
            (source_dir / "libcrypto.a", output_dir / "libcrypto.android.a"),
        ]
    if target == "ios":
        return [
            (source_dir / "libssl.a", output_dir / "libssl.ios.a"),
            (source_dir / "libcrypto.a", output_dir / "libcrypto.ios.a"),
        ]
    if target == "iossim":
        return [
            (source_dir / "libssl.a", output_dir / "libssl.iossim.a"),
            (source_dir / "libcrypto.a", output_dir / "libcrypto.iossim.a"),
        ]
    if host_os == "darwin":
        if mode == "shared":
            return [
                (source_dir / "libssl.3.dylib", output_dir / "libssl.3.dylib"),
                (source_dir / "libcrypto.3.dylib", output_dir / "libcrypto.3.dylib"),
            ]
        return [
            (source_dir / "libssl.a", output_dir / "libssl.darwin.a"),
            (source_dir / "libcrypto.a", output_dir / "libcrypto.darwin.a"),
        ]
    if host_os == "linux":
        if mode == "shared":
            return [
                (source_dir / "libssl.so.3", output_dir / "libssl.so.3"),
                (source_dir / "libcrypto.so.3", output_dir / "libcrypto.so.3"),
            ]
        return [
            (source_dir / "libssl.a", output_dir / "libssl.linux.a"),
            (source_dir / "libcrypto.a", output_dir / "libcrypto.linux.a"),
        ]
    if host_os == "windows":
        if mode == "shared":
            return [
                (source_dir / "libssl.lib", output_dir / "libssl.lib"),
                (source_dir / "libcrypto.lib", output_dir / "libcrypto.lib"),
                (source_dir / f"libssl-3-{arch}.dll", output_dir / f"libssl-3-{arch}.dll"),
                (source_dir / f"libcrypto-3-{arch}.dll", output_dir / f"libcrypto-3-{arch}.dll"),
            ]
        return [
            (source_dir / "libssl.lib", output_dir / "libssl_static.lib"),
            (source_dir / "libcrypto.lib", output_dir / "libcrypto_static.lib"),
        ]
    raise SystemExit(f"Unsupported host OS: {host_os}")


def otool_install_id(dylib_path: Path) -> str:
    result = run_cmd(["otool", "-D", str(dylib_path)], capture=True)
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return lines[1] if len(lines) >= 2 else ""


def otool_linked_libs(dylib_path: Path) -> list[str]:
    result = run_cmd(["otool", "-L", str(dylib_path)], capture=True)
    libs: list[str] = []
    for line in result.stdout.splitlines()[1:]:
        stripped = line.strip()
        if not stripped:
            continue
        libs.append(stripped.split(" (", 1)[0])
    return libs


def fix_darwin_shared_dylibs(output_dir: Path, dry_run: bool) -> None:
    libcrypto = output_dir / "libcrypto.3.dylib"
    libssl = output_dir / "libssl.3.dylib"

    if dry_run:
        run_cmd(["install_name_tool", "-id", DARWIN_LIBCRYPTO_ID, str(libcrypto)], dry_run=True)
        run_cmd(["install_name_tool", "-id", DARWIN_LIBSSL_ID, str(libssl)], dry_run=True)
        print(f"[dry-run] rewrite any non-@rpath libcrypto.3.dylib reference in {libssl} to {DARWIN_LIBCRYPTO_ID}")
        run_cmd(["codesign", "--force", "--sign", "-", str(libcrypto)], dry_run=True)
        run_cmd(["codesign", "--force", "--sign", "-", str(libssl)], dry_run=True)
        return

    run_cmd(["install_name_tool", "-id", DARWIN_LIBCRYPTO_ID, str(libcrypto)])
    run_cmd(["install_name_tool", "-id", DARWIN_LIBSSL_ID, str(libssl)])

    for dep in otool_linked_libs(libssl):
        if Path(dep).name == "libcrypto.3.dylib" and dep != DARWIN_LIBCRYPTO_ID:
            print(f"Rewriting libcrypto reference in {libssl.name} ({dep} -> {DARWIN_LIBCRYPTO_ID})...")
            run_cmd(["install_name_tool", "-change", dep, DARWIN_LIBCRYPTO_ID, str(libssl)])

    for dylib in (libcrypto, libssl):
        run_cmd(["codesign", "--force", "--sign", "-", str(dylib)])


def verify_darwin_shared_dylibs(output_dir: Path) -> None:
    libcrypto = output_dir / "libcrypto.3.dylib"
    libssl = output_dir / "libssl.3.dylib"

    crypto_id = otool_install_id(libcrypto)
    if crypto_id != DARWIN_LIBCRYPTO_ID:
        raise SystemExit(f"Unexpected install name on {libcrypto}: {crypto_id!r} (expected {DARWIN_LIBCRYPTO_ID!r})")

    ssl_id = otool_install_id(libssl)
    if ssl_id != DARWIN_LIBSSL_ID:
        raise SystemExit(f"Unexpected install name on {libssl}: {ssl_id!r} (expected {DARWIN_LIBSSL_ID!r})")

    ssl_deps = otool_linked_libs(libssl)
    if DARWIN_LIBCRYPTO_ID not in ssl_deps:
        raise SystemExit(f"Expected {DARWIN_LIBCRYPTO_ID} dependency in {libssl}, got: {ssl_deps}")

    for dylib in (libcrypto, libssl):
        bad_refs = [dep for dep in otool_linked_libs(dylib) if dep.startswith("/usr/local/")]
        if bad_refs:
            raise SystemExit(f"Unexpected /usr/local/ reference in {dylib}: {bad_refs}")
        run_cmd(["codesign", "--verify", "--strict", str(dylib)], capture=True)


def build_variant(
    source_dir: Path,
    output_dir: Path,
    host_os: str,
    target: str,
    arch: str,
    mode: str,
    jobs: int,
    android_api: str,
    ios_min_os: str,
    dry_run: bool,
) -> None:
    reset_checkout(source_dir, dry_run=dry_run)
    shared_flag = "shared" if mode == "shared" else "no-shared"
    env = os.environ.copy()

    if target == "android":
        ndk, llvm_bin = resolve_android_ndk(dry_run=dry_run)
        env["ANDROID_NDK_ROOT"] = str(ndk)
        env["PATH"] = f"{llvm_bin}{os.pathsep}{env.get('PATH', '')}"
        openssl_target = "android-arm64" if arch == "arm64" else "android-x86_64"
        configure_cmd = [
            "perl",
            "Configure",
            openssl_target,
            f"-D__ANDROID_API__={android_api}",
            "no-tests",
            shared_flag,
        ]
        build_cmd = ["make", f"-j{jobs}", "build_libs"]
    elif target == "ios":
        configure_cmd = [
            "perl",
            "Configure",
            "ios64-xcrun",
            "no-tests",
            "no-shared",
            f"-miphoneos-version-min={ios_min_os}",
        ]
        build_cmd = ["make", f"-j{jobs}", "build_libs"]
    elif target == "iossim":
        openssl_target = "iossimulator-arm64-xcrun" if arch == "arm64" else "iossimulator-x86_64-xcrun"
        configure_cmd = [
            "perl",
            "Configure",
            openssl_target,
            "no-tests",
            "no-shared",
            f"-mios-simulator-version-min={ios_min_os}",
        ]
        build_cmd = ["make", f"-j{jobs}", "build_libs"]
    elif host_os == "windows":
        openssl_target = "VC-WIN64-ARM" if arch == "arm64" else "VC-WIN64A"
        configure_cmd = ["perl", "Configure", openssl_target, "no-tests", shared_flag]
        build_cmd = ["nmake", "/nologo"]
    else:
        configure_cmd = ["./config", "no-tests", shared_flag]
        build_cmd = ["make", f"-j{jobs}", "build_libs"]

    platform_label = output_platform_dir(host_os, target, arch)
    print(f"Configuring OpenSSL ({mode}) for {platform_label}...")
    run_cmd(configure_cmd, cwd=source_dir, env=env, dry_run=dry_run)

    print(f"Building OpenSSL ({mode}) for {platform_label}...")
    run_cmd(build_cmd, cwd=source_dir, env=env, dry_run=dry_run)

    if not dry_run:
        output_dir.mkdir(parents=True, exist_ok=True)
    for src, dst in artifact_copies(source_dir, output_dir, host_os, target, arch, mode):
        if dry_run:
            print(f"[dry-run] copy {src} -> {dst}")
            continue
        if not src.is_file():
            raise SystemExit(f"Expected build output missing: {src}")
        shutil.copy2(src, dst)

    if target == "host" and host_os == "darwin" and mode == "shared":
        fix_darwin_shared_dylibs(output_dir, dry_run=dry_run)


def verify_artifacts(output_dir: Path, host_os: str, target: str, arch: str, mode: str) -> None:
    artifacts = expected_artifacts(output_dir, host_os, target, arch, mode)
    missing_or_empty: list[Path] = []
    for path in artifacts:
        if not path.is_file() or path.stat().st_size == 0:
            missing_or_empty.append(path)
    if missing_or_empty:
        formatted = "\n".join(f"  - {path}" for path in missing_or_empty)
        raise SystemExit(f"Missing or empty artifacts:\n{formatted}")
    if target == "host" and host_os == "darwin" and mode in {"all", "shared"}:
        verify_darwin_shared_dylibs(output_dir)
    for path in artifacts:
        print(f"Verified {path} ({path.stat().st_size} bytes)")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build OpenSSL native libraries for odin-openssl.")
    parser.add_argument(
        "--target",
        choices=("host", "android", "ios", "iossim"),
        default="host",
        help="Target platform (default: host).",
    )
    parser.add_argument(
        "--mode",
        choices=("all", "shared", "static"),
        default=None,
        help="Build mode to run or verify (default: all for host/android, static for ios/iossim).",
    )
    parser.add_argument(
        "--arch",
        default=None,
        help="Target architecture override (x64 or arm64; auto-detected for host, arm64 for mobile).",
    )
    parser.add_argument(
        "--android-api",
        default=os.environ.get("ANDROID_API", DEFAULT_ANDROID_API),
        help=f"Android API level (default: ANDROID_API or {DEFAULT_ANDROID_API}).",
    )
    parser.add_argument(
        "--ios-min-os",
        default=os.environ.get("IOS_MIN_OS") or os.environ.get("IOS_SIM_MIN") or DEFAULT_IOS_MIN_OS,
        help=f"Minimum iOS / iOS Simulator OS version (default: IOS_MIN_OS/IOS_SIM_MIN or {DEFAULT_IOS_MIN_OS}).",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=os.cpu_count() or 1,
        help="Number of parallel build jobs (default: CPU count).",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Verify expected artifacts exist and are valid without building.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned actions without executing mutating commands.",
    )
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    base_dir = Path(__file__).resolve().parent
    host_os = detect_os()
    if args.target in {"ios", "iossim"} and host_os != "darwin":
        raise SystemExit(f"Target {args.target} requires macOS (current host: {platform.system()})")

    arch = resolve_arch(host_os, args.target, args.arch)
    mode = resolve_mode(args.target, args.mode)
    output_dir = base_dir / output_platform_dir(host_os, args.target, arch)
    source_dir = base_dir / OPENSSL_DIR

    if args.verify_only:
        verify_artifacts(output_dir, host_os, args.target, arch, mode)
        return 0

    if args.target == "host" and host_os == "windows":
        ensure_tool("perl", dry_run=args.dry_run)
        ensure_tool("nmake", dry_run=args.dry_run)
    elif args.target in {"android", "ios", "iossim"}:
        ensure_tool("perl", dry_run=args.dry_run)
        ensure_tool("make", dry_run=args.dry_run)

    ensure_upstream_source(source_dir, OPENSSL_REMOTE, OPENSSL_REF, dry_run=args.dry_run)

    modes = ("shared", "static") if mode == "all" else (mode,)
    for item in modes:
        build_variant(
            source_dir,
            output_dir,
            host_os,
            args.target,
            arch,
            item,
            args.jobs,
            args.android_api,
            args.ios_min_os,
            dry_run=args.dry_run,
        )

    if args.dry_run:
        print(f"[dry-run] verify {mode} artifacts in {output_dir}")
        return 0

    verify_artifacts(output_dir, host_os, args.target, arch, mode)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
