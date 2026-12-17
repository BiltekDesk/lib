#!/usr/bin/env python3

import os
import glob
import contextlib
import pathlib
import platform
import zipfile
import urllib.request
import shutil
import hashlib
import argparse
import sys
import re
import subprocess
from pathlib import Path
from dotenv import load_dotenv
from distutils.dir_util import copy_tree

load_dotenv()

def system2(cmd):
    exit_code = os.system(cmd)
    if exit_code != 0:
        sys.stderr.write(f"Error occurred when executing: `{cmd}`. Exiting.\n")
        sys.exit(-1)

# Captured at import, while cwd is still the repo root: before Python 3.9 the main script's __file__
# stays relative (bpo-20443), so abspath() re-resolves it against the cwd -- and the ubuntu18.04
# packaging container runs 3.6 and chdir's into flutter/ before it reaches the libdrmtap code.
REPO_ROOT = os.path.dirname(os.path.abspath(__file__))

app_name = os.getenv("APP_NAME")

enable_printer_key = "ENABLE_PRINTER"
enable_printer = os.getenv(enable_printer_key) == 1 or os.getenv(enable_printer_key) == "1" or os.getenv(enable_printer_key) == True or str(os.getenv(enable_printer_key)).lower() == "true"
app_name_l = app_name.lower()

windows = platform.platform().startswith('Windows')
osx = platform.platform().startswith(
    'Darwin') or platform.platform().startswith("macOS")
hbb_name = app_name_l + ('.exe' if windows else '')
exe_path = 'target/release/' + hbb_name
if windows:
    win_arch = 'arm64' if platform.machine().lower() in ('arm64', 'aarch64') else 'x64'
    flutter_build_dir = f'build/windows/{win_arch}/runner/Release/'
elif osx:
    flutter_build_dir = 'build/macos/Build/Products/Release/'
else:
    flutter_build_dir = 'build/linux/x64/release/bundle/'
flutter_build_dir_2 = f'flutter/{flutter_build_dir}'

skip_cargo = False
include_debug = False
workflow = False
publisher = False
pub_name = ""

def platform_check(platforms):
    if windows:
        return 'windows' in platforms
    elif osx:
        return 'osx' in platforms
    else:
        return 'linux' in platforms


python_cmd = "python" # or python3
if platform_check("linux"):
    python_cmd = "python3"

def move_file(source, dest):
    if os.path.exists(dest):
        os.replace(source, dest)
    else:
        os.rename(source, dest)

def get_deb_arch() -> str:
    custom_arch = os.environ.get("DEB_ARCH")
    if custom_arch is None:
        return "amd64"
    return custom_arch

def get_deb_extra_depends() -> str:
    custom_arch = os.environ.get("DEB_ARCH")
    if custom_arch == "armhf": # for arm32v7 libsciter-gtk.so
        return ", libatomic1"
    if custom_arch == "riscv64": # libvpx/libaom are static; these come from the distribution
        # Cross-built on Ubuntu 24.04 (glibc 2.39, g++ 13): keep apt from installing it on older releases.
        # Flutter >= 3.44 renders through its own EGL OpenGL ES contexts, and libepoxy aborts when
        # libGLESv2.so.2 cannot be loaded, so the GUI does not start without libegl1 and libgles2.
        return ", libc6 (>= 2.39), libstdc++6 (>= 13), libopus0, libyuv0, libsodium23, libegl1, libgles2"
    return ""

def get_version():
    with open("Cargo.toml", encoding="utf-8") as fh:
        for line in fh:
            if line.startswith("version"):
                return line.replace("version", "").replace("=", "").replace('"', '').strip()
    return ''

def get_version_str(version):
    return f"-{version}" if not workflow else ""

def parse_rc_features(feature):
    available_features = {}
    apply_features = {}
    if not feature:
        feature = []

    def get_all_features():
        features = []
        for (feat, feat_info) in available_features.items():
            if platform_check(feat_info['platform']):
                features.append(feat)
        return features

    if isinstance(feature, str) and feature.upper() == 'ALL':
        return get_all_features()
    elif isinstance(feature, list):
        if windows:
            # download third party is deprecated, we use github ci instead.
            # feature.append('PrivacyMode')
            pass
        for feat in feature:
            if isinstance(feat, str) and feat.upper() == 'ALL':
                return get_all_features()
            if feat in available_features:
                if platform_check(available_features[feat]['platform']):
                    apply_features[feat] = available_features[feat]
            else:
                print(f'Unrecognized feature {feat}')
        return apply_features
    else:
        raise Exception(f'Unsupported features param {feature}')


def make_parser():
    parser = argparse.ArgumentParser(description='Build script.')
    parser.add_argument(
        '-f',
        '--feature',
        dest='feature',
        metavar='N',
        type=str,
        nargs='+',
        default='',
        help='Integrate features, windows only.'
             'Available: [Not used for now]. Special value is "ALL" and empty "". Default is empty.')
    
    parser.add_argument(
        '--test',
        action='store_true',
        help='Test functions'
    )
    parser.add_argument('--flutter', action='store_true',
                        help='Build flutter package', default=False)
    parser.add_argument('--flatpak', action='store_true',
                        help='Build flatpak package', default=False)
    parser.add_argument('--appimage', action='store_true',
                        help='Build appimage package', default=False)
    parser.add_argument(
        '--hwcodec',
        action='store_true',
        help='Enable feature hwcodec' + (
            '' if windows or osx else ', need libva-dev.')
    )
    parser.add_argument(
        '--vram',
        action='store_true',
        help='Enable feature vram, only available on windows now.'
    )
    parser.add_argument(
        '--portable',
        action='store_true',
        help='Build windows portable'
    )
    parser.add_argument(
        '--run',
        type=str,
        nargs='?',
        const='default',
        default=None,
        help='Run application on default device. Only supported with --flutter'
    )
    parser.add_argument(
        '--msi',
        action='store_true',
        help='Build windows msi'
    )
    parser.add_argument(
        '--unix-file-copy-paste',
        action='store_true',
        help='Build with unix file copy paste feature'
    )
    parser.add_argument(
        '--no-drm',
        action='store_true',
        help='Linux only: build without the DRM/KMS capture backend (on by default for Flutter '
             'builds; it bundles libdrmtap.so, dlopen-ed in-process by the root service)'
    )
    parser.add_argument(
        '--print-features',
        action='store_true',
        help='Print the cargo feature list these flags select, and exit without building. For a '
             'caller that runs its own cargo line and then packages with --skip-cargo: it can ask '
             'for the list rather than repeat it, so the two cannot drift.'
    )
    parser.add_argument(
        '--skip-cargo',
        action='store_true',
        help='Skip cargo build process, only flutter version + Linux supported currently'
    )
    parser.add_argument(
        '--workflow',
        action='store_true',
        help='Set github workflow mode'
    )
    parser.add_argument(
        '--debug',
        action='store_true',
        help='Include debug build for only debug purposes'
    )
    if windows:
        parser.add_argument(
            '--skip-portable-pack',
            action='store_true',
            help='Skip packing, only flutter version + Windows supported'
        )
    
    parser.add_argument(
        '--android-deps',
        action='store_true',
        help='Builds android dependencies'
    )

    parser.add_argument(
        '--apk',
        action='store_true',
        help='Builds apk version.'
    )
    parser.add_argument(
        '--bundle',
        action='store_true',
        help='Builds appbundle for Google Play'
    )
    parser.add_argument(
        '--split-per-abi',
        action='store_true',
        help='Splits builds for architectures'
    )
    parser.add_argument(
        "--package",
        type=str
    )
    
    parser.add_argument(
        '--publisher',
        action='store_true',
        help="""
        Disables restrictions (Licensing, connection time limits etc.)
        You don't have to change ENABLE_LICENSING variable when build for no restrictions
        """
    )
    if osx:
        parser.add_argument(
            '--screencapturekit',
            action='store_true',
            help='Enable feature screencapturekit'
        )
    return parser


# Generate build script for docker
#
# it assumes all build dependencies are installed in environments
# Note: do not use it in bare metal, or may break build environments
def generate_build_script_for_docker():
    with open("/tmp/build.sh", "w") as f:
        f.write('''
            #!/bin/bash
            # environment
            export CPATH="$(clang -v 2>&1 | grep "Selected GCC installation: " | cut -d' ' -f4-)/include"
            # flutter
            pushd /opt
            wget https://storage.googleapis.com/flutter_infra_release/releases/stable/linux/flutter_linux_3.0.5-stable.tar.xz
            tar -xvf flutter_linux_3.0.5-stable.tar.xz
            export PATH=`pwd`/flutter/bin:$PATH
            popd
            # flutter_rust_bridge
            dart pub global activate ffigen --version 5.0.1
            pushd /tmp && git clone https://github.com/SoLongAndThanksForAllThePizza/flutter_rust_bridge --depth=1 && popd
            pushd /tmp/flutter_rust_bridge/frb_codegen && cargo install --path . --locked && popd
            pushd flutter && flutter pub get && popd
            ~/.cargo/bin/flutter_rust_bridge_codegen --rust-input ./src/flutter_ffi.rs --dart-output ./flutter/lib/generated_bridge.dart
            # install vcpkg
            pushd /opt
            export VCPKG_ROOT=`pwd`/vcpkg
            git clone https://github.com/microsoft/vcpkg
            pushd vcpkg
            git checkout 120deac3062162151622ca4860575a33844ba10b
            popd
            vcpkg/bootstrap-vcpkg.sh
            popd
            $VCPKG_ROOT/vcpkg install --x-install-root="$VCPKG_ROOT/installed"
            # build biltekdesk
            ./build.py --flutter --hwcodec
        ''')
    system2("chmod +x /tmp/build.sh")
    system2("bash /tmp/build.sh")


# Downloading third party resources is deprecated.
# We can use this function in an offline build environment.
# Even in an online environment, we recommend building third-party resources yourself.
def download_extract_features(features, res_dir):
    import re

    proxy = ''

    def req(url):
        if not proxy:
            return url
        else:
            r = urllib.request.Request(url)
            r.set_proxy(proxy, 'http')
            r.set_proxy(proxy, 'https')
            return r

    for (feat, feat_info) in features.items():
        includes = feat_info['include'] if 'include' in feat_info and feat_info['include'] else []
        includes = [re.compile(p) for p in includes]
        excludes = feat_info['exclude'] if 'exclude' in feat_info and feat_info['exclude'] else []
        excludes = [re.compile(p) for p in excludes]

        print(f'{feat} download begin')
        download_filename = feat_info['zip_url'].split('/')[-1]
        checksum_md5_response = urllib.request.urlopen(
            req(feat_info['checksum_url']))
        for line in checksum_md5_response.read().decode('utf-8').splitlines():
            if line.split()[1] == download_filename:
                checksum_md5 = line.split()[0]
                filename, _headers = urllib.request.urlretrieve(feat_info['zip_url'],
                                                                download_filename)
                md5 = hashlib.md5(open(filename, 'rb').read()).hexdigest()
                if checksum_md5 != md5:
                    raise Exception(f'{feat} download failed')
                print(f'{feat} download end. extract bein')
                zip_file = zipfile.ZipFile(filename)
                zip_list = zip_file.namelist()
                for f in zip_list:
                    file_exclude = False
                    for p in excludes:
                        if p.match(f) is not None:
                            file_exclude = True
                            break
                    if file_exclude:
                        continue

                    file_include = False if includes else True
                    for p in includes:
                        if p.match(f) is not None:
                            file_include = True
                            break
                    if file_include:
                        print(f'extract file {f}')
                        zip_file.extract(f, res_dir)
                zip_file.close()
                os.remove(download_filename)
                print(f'{feat} extract end')


def external_resources(flutter, args, res_dir):
    features = parse_rc_features(args.feature)
    if not features:
        return

    print(f'Build with features {list(features.keys())}')
    if os.path.isdir(res_dir) and not os.path.islink(res_dir):
        shutil.rmtree(res_dir)
    elif os.path.exists(res_dir):
        raise Exception(f'Find file {res_dir}, not a directory')
    os.makedirs(res_dir, exist_ok=True)
    download_extract_features(features, res_dir)
    if flutter:
        os.makedirs(flutter_build_dir_2, exist_ok=True)
        for f in pathlib.Path(res_dir).iterdir():
            print(f'{f}')
            if f.is_file():
                shutil.copy2(f, flutter_build_dir_2)
            else:
                shutil.copytree(f, f'{flutter_build_dir_2}{f.stem}')

def linux_packaging_branch():
    """Which packaging path `main()` will take on THIS host.
    MUST mirror the elif chain in main() (pacman / yum / zypper / else), and exists so the drm
    backend is compiled in only where the package can carry libdrmtap: the `deb` branch
    (`build_flutter_deb`) and the pacman Flutter branch (PKGBUILD). The yum and zypper branches
    build Sciter rpms from res/rpm.spec and res/rpm-suse.spec, which do not.
    """
    if os.path.isfile('/usr/bin/pacman'):
        return 'pacman'
    if os.path.isfile('/usr/bin/yum'):
        return 'yum'
    if os.path.isfile('/usr/bin/zypper'):
        return 'zypper'
    return 'deb'

def get_features(args):
    features = ['inline'] if not args.flutter else []
    if args.hwcodec:
        features.append('hwcodec')
    if args.vram:
        features.append('vram')
    if args.flutter:
        features.append('flutter')
    else:
        features.append('native-bin')
    if args.unix_file_copy_paste:
        features.append('unix-file-copy-paste')
    # The backend is off at runtime until the user turns on allow-drm-capture, so every Linux
    # Flutter package carries it.
    if (args.flutter and not (windows or osx) and not args.no_drm
            and linux_packaging_branch() in ('deb', 'pacman')):
        features.append('drm')
        # The display wake is its own compile gate on top of `drm`: it reaches a machine whose
        # screen went dark, which is the unattended case DRM capture is for. It is also switchable
        # at runtime; see OPTION_ENABLE_DRM_DISPLAY_WAKE.
        features.append('drm-wake')
    if osx:
        if args.screencapturekit:
            features.append('screencapturekit')
    if not args.flatpak and not args.appimage:
        print("features:", features)
    return features

def generate_file_deb(version, file_path, content):
    system2('/bin/rm -rf %s' % file_path)
    file = open(file_path, "w")
    file.write(content)
    file.close()

def generate_control_file(version):
    control_file_path = "../res/DEBIAN/control"

    content = """Package: biltekdesk
Section: net
Priority: optional
Version: %s
Architecture: %s
Maintainer: Biltek Ofis ve Bilisim Sistemleri <desk@biltekbilgisayar.com.tr>
Homepage: https://desk.biltekbilgisayar.com.tr
Depends: libgtk-3-0t64 | libgtk-3-0, libxcb-randr0, libxdo3 | libxdo4, libxfixes3, libxcb-shape0, libxcb-xfixes0, libasound2t64 | libasound2, libsystemd0, curl, libva2, libva-drm2, libva-x11-2, libgstreamer-plugins-base1.0-0, gstreamer1.0-pipewire%s
Recommends: libayatana-appindicator3-1, libdrm2 (>= 2.4.101), libegl1, libgles2
Conflicts: biltekdesk-unattended-wayland
Replaces: biltekdesk-unattended-wayland
Description: A remote control software.
""" % (version, get_deb_arch(), get_deb_extra_depends())
    generate_file_deb(version, control_file_path, content)

def generate_license_file(version):
    system2('mkdir -p tmpdeb/usr/share/doc/biltekdesk/')
    license_file_path = "tmpdeb/usr/share/doc/biltekdesk/copyright"
    content = """Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: BiltekDesk
Upstream-Contact: desk@biltekbilgisayar.com.tr
Source: https://desk.biltekbilgisayar.com.tr

License: AGPL-3.0
"""
    generate_file_deb(version, license_file_path, content)

def ffi_bindgen_function_refactor():
    # workaround ffigen
    system2(
        'sed -i "s/ffi.NativeFunction<ffi.Bool Function(DartPort/ffi.NativeFunction<ffi.Uint8 Function(DartPort/g" flutter/lib/generated_bridge.dart')

# libdrmtap is fetched at build time from the biltekdesk fork at a pinned
# commit — the same way biltekdesk sources its other native build deps (vcpkg,
# flutter_rust_bridge, ...), rather than carrying a git submodule. It is the ONLY
# pin for the drm backend: biltekdesk dlopens this .so at runtime and does not depend on
# the libdrmtap-sys crate (whose build.rs would statically link the C tree, a helper and
# libdrm/seccomp/cap). DRMTAP_REPO, DRMTAP_SHA and DRMTAP_PREBUILT_DIR override it for local testing
# or another fork, and each requires DRMTAP_ALLOW_UNPINNED=1 alongside it (see below).
# The commit is fetched directly by sha, so no branch or tag name takes part in the build: see
# build_libdrmtap_so(). This is the SINGLE source of truth for the pin, deliberately not duplicated in
# any workflow, so a bump is one edit here (plus the informational version comment in
# libs/scrap/Cargo.toml). This commit is libdrmtap v0.6.4.
LIBDRMTAP_REPO_PINNED = 'https://github.com/BiltekDesk/libdrmtap'
LIBDRMTAP_SHA_PINNED = '749001183d9ca089fb319e65ec9f80c8e8098fa1'
LIBDRMTAP_REPO = os.environ.get('DRMTAP_REPO', LIBDRMTAP_REPO_PINNED)
LIBDRMTAP_SHA = os.environ.get('DRMTAP_SHA', LIBDRMTAP_SHA_PINNED)
# Every way of getting a different .so than the pin needs the same explicit opt-in. Otherwise the
# claim this feature rests on -- that the privileged capture library is the reviewed object at
# LIBDRMTAP_SHA_PINNED -- would hold only as long as nobody happened to have one of these set, and a
# build that silently used something else would be indistinguishable from one that did not.
# DRMTAP_PREBUILT_DIR is in the list because it is the widest of the three: it skips both the fetch
# and the sha verification and hands over an object built from nothing this script can see.
DRMTAP_UNPINNED_OK = os.environ.get('DRMTAP_ALLOW_UNPINNED') == '1'


def _prebuilt_dir_is_the_pinned_checkout(prebuilt_dir):
    # A .so built from this repo's own third_party/libdrmtap at the pinned sha is the pinned object,
    # not an override, so it must not need the opt-in. This is how CI hands the library from a step
    # that has meson to a packaging container that does not.
    src = os.path.join(REPO_ROOT, 'third_party', 'libdrmtap')
    try:
        inside = os.path.commonpath([os.path.abspath(prebuilt_dir), src]) == src
    except ValueError:
        return False
    if not inside or not os.path.isdir(os.path.join(src, '.git')):
        return False
    try:
        head = subprocess.check_output(['git', '-C', src, 'rev-parse', 'HEAD']).decode().strip()
    except (subprocess.SubprocessError, OSError):
        return False
    return head == LIBDRMTAP_SHA


def _validate_libdrmtap_pin():
    # Called from build_libdrmtap_so(), NOT at import: a build without drm (--no-drm) must stay
    # byte-identical to upstream in behaviour too, and leftover DRMTAP_* variables in the
    # environment (or a malformed sha) must not be able to fail a build that never touches
    # libdrmtap.
    # `or None` so an empty value reads as unset here exactly as it does in build_libdrmtap_so(),
    # which tests it for truthiness.
    prebuilt = os.environ.get('DRMTAP_PREBUILT_DIR') or None
    if prebuilt and _prebuilt_dir_is_the_pinned_checkout(prebuilt):
        prebuilt = None
    overridden = [
        name
        for name, value, pinned in (
            ('DRMTAP_REPO', LIBDRMTAP_REPO, LIBDRMTAP_REPO_PINNED),
            ('DRMTAP_SHA', LIBDRMTAP_SHA, LIBDRMTAP_SHA_PINNED),
            ('DRMTAP_PREBUILT_DIR', prebuilt, None),
        )
        if value != pinned
    ]
    if overridden and not DRMTAP_UNPINNED_OK:
        raise Exception(
            f'{", ".join(overridden)} would build libdrmtap from something other than the pinned '
            f'{LIBDRMTAP_REPO_PINNED} at {LIBDRMTAP_SHA_PINNED}. That is supported for local work and '
            'cross-builds, but it has to be deliberate: set DRMTAP_ALLOW_UNPINNED=1 as well.')
    if overridden:
        print(f'WARNING: libdrmtap is NOT the pinned build ({", ".join(overridden)} set)')
    # Both are interpolated into shell commands below, and both are env-overridable, so validate
    # their SHAPE before they get there. This is not only about a hostile environment: a truncated
    # or abbreviated sha would otherwise reach `git fetch` and fail with something far less obvious
    # than saying so here, and an abbreviated one would defeat the point of pinning.
    if not re.fullmatch(r'[0-9a-f]{40}', LIBDRMTAP_SHA):
        raise Exception(
            f'DRMTAP_SHA must be a full 40-character commit sha, got {LIBDRMTAP_SHA!r}')
    if not re.fullmatch(r'(https://|git@)[A-Za-z0-9._~:/@-]+', LIBDRMTAP_REPO):
        raise Exception(f'DRMTAP_REPO does not look like a git remote url: {LIBDRMTAP_REPO!r}')


def _single_real_so(paths, where):
    # Return the one real libdrmtap.so.0.* object among `paths`, failing if there are zero or several.
    # glob order is arbitrary, so silently taking [0] could ship a stale or wrong-arch object left
    # over from an earlier build; a mismatch should fail the build loudly instead.
    real = sorted(p for p in paths if os.path.isfile(p) and not os.path.islink(p))
    if len(real) != 1:
        raise Exception(
            f'expected exactly one real libdrmtap.so.0.* in {where}, found {len(real)}: {real}')
    return real[0]


def build_libdrmtap_so():
    # Build libdrmtap.so from the biltekdesk fork, fetched at the pinned LIBDRMTAP_SHA. The
    # pivot dlopen-s this .so in-process in the root service (which already holds
    # CAP_SYS_ADMIN) — no setcap helper, no privileged child. Only the shared
    # library target is built (the source also carries a helper binary we do not
    # ship). Returns the path to the built versioned .so (e.g. libdrmtap.so.0.4.x).
    _validate_libdrmtap_pin()
    # Allow a caller (e.g. CI) to build the .so ahead of time and hand it in via
    # DRMTAP_PREBUILT_DIR (must contain the real libdrmtap.so.0.* object).
    prebuilt_dir = os.environ.get('DRMTAP_PREBUILT_DIR')
    if prebuilt_dir:
        # DRMTAP_PREBUILT_DIR explicitly names the artifact source, so honor it strictly: fail
        # (rather than silently falling back to a source build) if it holds no single real .so.
        prebuilt = glob.glob(os.path.join(prebuilt_dir, 'libdrmtap.so.0.*'))
        so = _single_real_so(prebuilt, f'DRMTAP_PREBUILT_DIR={prebuilt_dir}')
        # Check the stub case HERE too, not only on the source path below. This is the widest
        # override of the three -- no fetch, no sha verification, an object built by something this
        # script cannot see -- so it is the likeliest to hand over a CPU-only build, and skipping the
        # assertion on exactly this path would leave the check guarding only the case that was
        # already trustworthy. The helper check rides along for the same reason, and it matters
        # more here than anywhere: this is the branch the packaging workflow takes.
        _assert_so_has_egl(so)
        _assert_so_has_no_helper(so)
        return so
    # Fetch the pinned source if it is not already present. third_party/libdrmtap is not a submodule
    # anymore; it is git-ignored. The commit is fetched BY SHA rather than by cloning a branch:
    # `clone --depth 1 --branch main` only ever fetches the tip, so the moment upstream pushes to
    # `main` the pinned commit is not in the shallow clone at all and the build fails on an unreachable
    # object. Fetching the sha needs no branch name, so it keeps working across every upstream push and
    # is immune to a ref being moved or repointed.
    src = os.path.join(REPO_ROOT, 'third_party', 'libdrmtap')
    if not os.path.exists(os.path.join(src, 'meson.build')):
        if os.path.isdir(src):
            shutil.rmtree(src)
        os.makedirs(src, exist_ok=True)
        system2(f'git -C "{src}" init -q')
        system2(f'git -C "{src}" remote add origin {LIBDRMTAP_REPO}')
        system2(f'git -C "{src}" fetch --depth 1 origin {LIBDRMTAP_SHA}')
        system2(f'git -C "{src}" checkout -q FETCH_HEAD')
    # Verify the pin whenever the source is a GIT checkout. A fetch by sha cannot resolve to anything
    # else, so this now guards the OTHER case: a reused checkout left by an earlier build at a
    # different pin, which is what a bump leaves behind. Reject and remove it so the next run re-fetches
    # cleanly. A NON-git tree placed here on purpose (a developer building unreleased local libdrmtap
    # source) has nothing to verify and is used as-is.
    if os.path.isdir(os.path.join(src, '.git')):
        got_sha = subprocess.check_output(
            ['git', '-C', src, 'rev-parse', 'HEAD']).decode().strip()
        if got_sha != LIBDRMTAP_SHA:
            shutil.rmtree(src, ignore_errors=True)
            raise Exception(
                f'libdrmtap at {src} is {got_sha}, expected {LIBDRMTAP_SHA} '
                f'(stale checkout from a different pin; removed, re-run to re-fetch)')
    build_dir = os.path.join(src, 'build-pkg')
    # Configure a fresh dir, or RE-configure one an earlier build left behind. Without the second
    # branch a build-pkg created before this option was added keeps its old configuration, meson
    # skips setup, and the compile produces a helper-enabled .so. The assertion below then fails
    # the build rather than shipping it, so this is a developer-build correctness fix and not a
    # security one -- but it turns a confusing failure into no failure at all.
    if not os.path.exists(os.path.join(build_dir, 'build.ninja')):
        # -Dhelper=disabled: biltekdesk never uses the privileged helper. The capture context is
        # opened only in the root service (every drmtap_open lives in src/ipc/drm.rs), which
        # already has CAP_SYS_ADMIN, and the unprivileged side opens a render node instead. Without
        # this the library still carries the fallback: a fork/exec that walks six hardcoded paths,
        # two of them under /usr/local, and execs the first that passes access(X_OK) with no check
        # of its owner or mode -- inside the ROOT process. The option compiles that path out
        # entirely. Requested by the maintainer on biltekdesk#16242.
        system2(f'meson setup "{build_dir}" "{src}" --buildtype=release -Dhelper=disabled')
    else:
        system2(f'meson configure "{build_dir}" -Dhelper=disabled')
    # Build only the shared library, not the bundled helper binary or the static archive. Since
    # libdrmtap 0.4.11 the project is `both_libraries` (a version-scripted .so + a static .a), so the
    # bare `drmtap` target is ambiguous ("drmtap:shared_library" vs "drmtap:static_library"); ask for
    # the shared one explicitly (biltekdesk dlopens the .so and never needs the archive).
    system2(f'meson compile -C "{build_dir}" drmtap:shared_library')
    sos = glob.glob(os.path.join(build_dir, 'libdrmtap.so.0.*'))
    # keep the real object (libdrmtap.so.0.4.x), not the .so/.so.0 symlinks or meson's .p dir, and
    # require exactly one so a stale object from an earlier build is never silently picked.
    so = _single_real_so(sos, f'the libdrmtap meson build dir {build_dir}')
    _assert_so_has_egl(so)
    _assert_so_has_no_helper(so)
    return so


def _assert_so_has_no_helper(so_path):
    # Asserted on the ARTIFACT for the same reason the EGL check is: a build flag cannot notice a
    # stale object left by an earlier build, or one substituted by hand, and `-Dhelper=disabled` is
    # silently accepted by meson versions that predate the option. What the option removes is the
    # whole fork/exec path, so the produced .so imports no socketpair and carries none of the
    # helper search paths; both go to zero, measured on libdrmtap 0.5.6 (4 -> 0 and 3 -> 0).
    #
    # This matters because the object is loaded by the ROOT service. With the path compiled in, a
    # caller that ever lost CAP_SYS_ADMIN would exec whatever sits at the first of six hardcoded
    # locations that passes access(X_OK), without checking its owner or its mode.
    with open(so_path, 'rb') as f:
        blob = f.read()
    found = [m.decode() for m in (b'socketpair', b'/usr/libexec/drmtap-helper') if m in blob]
    if found:
        raise Exception(
            f'{so_path} still carries the privileged-helper fallback ({", ".join(found)}). '
            f'It must be built with -Dhelper=disabled: biltekdesk captures as root and never uses '
            f'the helper, so this is a fork/exec path in the privileged process that nothing '
            f'reaches. Delete third_party/libdrmtap/build-pkg and rebuild.')


def _assert_so_has_egl(so_path):
    # libdrmtap treats egl/glesv2 as OPTIONAL dependencies: without their headers and pkg-config
    # files, meson silently builds a CPU-only stub. That stub still exports every symbol the loader
    # checks for, so nothing downstream notices -- and the split architecture depends entirely on the
    # unprivileged side EGL-detiling the scanout it receives. The result is a build where DRM capture
    # quietly degrades to PipeWire on every tiled-scanout host, which is most of them.
    #
    # Assert on the ARTIFACT rather than passing an option that demands it: `-Degl=enabled` exists
    # only in libdrmtap past 0.4.15, and checking what was actually produced also catches a stale or
    # hand-substituted object, which a build flag cannot.
    #
    # EGL is reached by lazy dlopen, on purpose, so that the privileged service never links the GPU
    # stack. That means there is no DT_NEEDED to look for and an ELF-level check reports "no EGL" on a
    # perfectly good library; the dlopen name and an extension symbol are what a CPU-only stub really
    # lacks.
    try:
        with open(so_path, 'rb') as f:
            blob = f.read()
    except OSError as err:
        raise Exception(f'cannot read the built libdrmtap at {so_path}: {err}') from err
    missing = [m for m in (b'libEGL.so.1', b'eglCreateImageKHR') if m not in blob]
    if missing:
        raise Exception(
            f'{so_path} looks like a CPU-only libdrmtap stub (missing '
            f'{", ".join(m.decode() for m in missing)}): the EGL detile path the split capture '
            'depends on is not in it, and DRM capture would silently fall back to PipeWire. '
            'Install the EGL development packages and rebuild (Debian/Ubuntu: libegl-dev '
            'libgles2-mesa-dev; Arch: mesa libglvnd).')

def assert_so_satisfies_the_runtime_abi_gate(so_path):
    """The .so we are about to ship must be one the RUNTIME will actually accept.
    `abi_accepted` in libs/scrap/src/common/drmtap_dl.rs is the only place the pinned library's
    version is ever validated, and it runs at dlopen time on the USER's machine. Nothing in the
    build or in CI compared the two, so the pin and the gate could drift apart and every existing
    assertion would still pass: the EGL check does not look at the version, the CI symbol contract
    does not call drmtap_version(), and the deb-contents regex matches any `libdrmtap.so.0.X.Y`.
    A green pipeline could therefore produce a deb in which DRM capture can never start, and the
    only symptom on the host is one log line before it falls back to the portal.
    So parse the gate out of the Rust and apply it here, to the object being staged. This is the
    same rule, not a copy of the numbers: if someone bumps the constants, this reads the new ones.
    """
    m = re.search(r'libdrmtap\.so\.(\d+)\.(\d+)\.(\d+)', os.path.basename(so_path))
    if not m:
        # Not a versioned soname (a local dev build, say). The gate cannot be evaluated, and
        # inventing a verdict would be worse than saying so.
        print(f'[drm] cannot read a version out of {so_path}; skipping the ABI-gate cross-check')
        return
    so_ver = tuple(int(g) for g in m.groups())
    # REPO_ROOT, not abspath(__file__): both callers have chdir'd into flutter/ by now.
    gate_path = os.path.join(REPO_ROOT, 'libs', 'scrap', 'src', 'common', 'drmtap_dl.rs')
    with open(gate_path) as f:
        gate_src = f.read()

    def _const(name):
        mm = re.search(rf'const {name}: c_int = (\d+);', gate_src)
        return int(mm.group(1)) if mm else None

    major, minor = _const('DRMTAP_ABI_MAJOR'), _const('DRMTAP_ABI_MINOR')
    mm = re.search(r'const DRMTAP_MIN_MINOR_PATCH: \(c_int, c_int\) = \((\d+), (\d+)\);', gate_src)
    floor = (int(mm.group(1)), int(mm.group(2))) if mm else None
    if major is None or minor is None or floor is None:
        raise Exception(
            'could not parse the libdrmtap ABI gate out of drmtap_dl.rs (DRMTAP_ABI_MAJOR / '
            'DRMTAP_ABI_MINOR / DRMTAP_MIN_MINOR_PATCH). The gate moved and this check did not; '
            'fix the check rather than removing it, or the pin and the gate can drift silently.')
    accepted = so_ver[0] == major and so_ver[1] <= minor and (so_ver[1], so_ver[2]) >= floor
    if not accepted:
        raise Exception(
            f'the libdrmtap being packaged is {so_ver[0]}.{so_ver[1]}.{so_ver[2]}, which the '
            f'runtime loader would REFUSE: drmtap_dl.rs accepts major {major}, from '
            f'{floor[0]}.{floor[1]} up to minor {minor}. Shipping it produces a deb whose DRM capture can never '
            'start. Move the build pin and the gate together, or fix whichever one is wrong.')
    print(f'[drm] libdrmtap {so_ver[0]}.{so_ver[1]}.{so_ver[2]} satisfies the runtime ABI gate '
          f'(major {major}, {floor[0]}.{floor[1]} up to minor {minor})')


def stage_libdrmtap_into_deb(so_path):
    # Put the built libdrmtap object plus its soname symlink into the staged deb. Only the soname
    # symlink is needed: libdrmtap is resolved by ABSOLUTE path (/usr/lib/biltekdesk/libdrmtap.so.0) at
    # the in-process dlopen site (drmtap_dl.rs), so the deb does NOT drop /usr/lib/biltekdesk into the
    # system-wide /etc/ld.so.conf.d search path, which would let this private library shadow a system
    # library for every binary on the host (Debian Policy 10.2 forbids that). No ld.so.conf.d drop-in
    # and no ldconfig trigger are shipped, so the stock postinst is used unchanged.
    assert_so_satisfies_the_runtime_abi_gate(so_path)
    so_basename = os.path.basename(so_path)
    system2('mkdir -p tmpdeb/usr/lib/biltekdesk')
    # Quoted: so_path comes from the repo root or from DRMTAP_PREBUILT_DIR, either of which can
    # contain a space, and an unquoted interpolation would split the argument and fail obscurely.
    system2(f'cp "{so_path}" tmpdeb/usr/lib/biltekdesk/')
    system2(f'ln -sf "{so_basename}" tmpdeb/usr/lib/biltekdesk/libdrmtap.so.0')

def build_flutter_deb(version, features):
    if not skip_cargo:
        cmd = f'cargo build --locked --features {features} --lib'
        if include_debug:
            system2(cmd)
        system2(f'{cmd} --release')
        ffi_bindgen_function_refactor()
    os.chdir('flutter')
    deb_cmd = 'flutter build linux --dart-define-from-file=../.env'
    if publisher:
        deb_cmd += " --dart-define=PUBLISHER_BUILD=1"
    system2(f'{deb_cmd} --release')
    system2('mkdir -p tmpdeb/usr/bin/')
    system2('mkdir -p tmpdeb/usr/share/biltekdesk')
    system2('mkdir -p tmpdeb/usr/share/biltekdesk/files/systemd/')
    system2('mkdir -p tmpdeb/usr/share/icons/hicolor/256x256/apps/')
    system2('mkdir -p tmpdeb/usr/share/icons/hicolor/scalable/apps/')
    system2('mkdir -p tmpdeb/usr/share/applications/')
    system2('mkdir -p tmpdeb/usr/share/polkit-1/actions')
    system2('rm tmpdeb/usr/bin/biltekdesk || true')
    system2(
        f'cp -r {flutter_build_dir}/* tmpdeb/usr/share/biltekdesk/')
    system2(
        'cp ../res/biltekdesk.service tmpdeb/usr/share/biltekdesk/files/systemd/')
    system2(
        'cp ../res/128x128@2x.png tmpdeb/usr/share/icons/hicolor/256x256/apps/biltekdesk.png')
    system2(
        'cp ../res/scalable.svg tmpdeb/usr/share/icons/hicolor/scalable/apps/biltekdesk.svg')
    system2(
        'cp ../res/biltekdesk.desktop tmpdeb/usr/share/applications/biltekdesk.desktop')
    system2(
        'cp ../res/biltekdesk-link.desktop tmpdeb/usr/share/applications/biltekdesk-link.desktop')
    system2(
        "echo \"#!/bin/sh\" >> tmpdeb/usr/share/biltekdesk/files/polkit && chmod a+x tmpdeb/usr/share/biltekdesk/files/polkit")
    # Bundle libdrmtap.so only when this build actually enabled the `drm` feature (not with
    # --no-drm). The root service dlopens it in-process by absolute path.
    # `features` is the comma-joined string, so split it: a bare substring test would also match any
    # future feature merely containing "drm" (drm-lease, vaapi-drm).
    ships_so = 'drm' in features.split(',')
    if ships_so:
        # Same artifact assertion as the --package path. Under --skip-cargo nothing here rebuilt the
        # binary, so `features` says what was ASKED for while the staged bundle can be anything.
        assert_staged_binary_is_drm()
        stage_libdrmtap_into_deb(build_libdrmtap_so())
    system2('mkdir -p tmpdeb/DEBIAN')
    generate_control_file(version)
    generate_license_file(version)
    system2('cp -a ../res/DEBIAN/* tmpdeb/DEBIAN/')
    md5_file_folder("tmpdeb/")
    system2('dpkg-deb -b tmpdeb biltekdesk.deb;')

    system2('/bin/rm -rf tmpdeb/')
    system2('/bin/rm -rf ../res/DEBIAN/control')
    if workflow:
        move_file('biltekdesk.deb', f'../biltekdesk{pub_name}.deb')
    else:
        move_file('biltekdesk.deb', f'../biltekdesk-{version}{pub_name}.deb')
    os.chdir("..")


DRMTAP_DLOPEN_MARKER = b'/usr/lib/biltekdesk/libdrmtap.so.0'
# Present only when `drm-wake` is compiled in: the runtime option constant is itself
# #[cfg(feature = "drm-wake")] (src/ipc/drm.rs). The dlopen marker above cannot stand in for it -
# `--features drm` alone produces a binary that carries the dlopen path and NO wake code, and that
# is exactly the deb this assertion is here to refuse.
DRMTAP_WAKE_MARKER = b'enable-drm-display-wake'


def _carries_drmtap_marker(path, marker=DRMTAP_DLOPEN_MARKER):
    # Chunked, with an overlap of len(marker)-1 so the marker cannot be missed at a chunk boundary:
    # libbd.so is ~45 MB and there is no reason to hold it all in memory, and the `with`
    # closes deterministically instead of relying on refcounting.
    with open(path, 'rb') as f:
        tail = b''
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                return False
            if marker in tail + chunk:
                return True
            tail = chunk[-(len(marker) - 1):]


def assert_staged_binary_is_drm():
    """The staged BINARY must really be a drm build before libdrmtap is packaged with it. Under
    `--skip-cargo` (how CI packages) nothing here rebuilt the binary, so `features` says what was
    asked for while the staged bundle can be anything. The marker is the absolute dlopen path from
    drmtap_dl.rs, present only when the feature is compiled in -- assert what was produced, not
    what was asked for.
    """
    binaries = [p for p in glob.glob('tmpdeb/usr/share/biltekdesk/lib/libbd.so')
                + glob.glob('tmpdeb/usr/share/biltekdesk/biltekdesk') if os.path.isfile(p)]
    if not any(_carries_drmtap_marker(p) for p in binaries):
        raise Exception(
            f'the build enabled drm but the staged bundle does not look like a drm build (no '
            f'{DRMTAP_DLOPEN_MARKER.decode()} dlopen path in {binaries or "any staged binary"}); '
            'the cargo line that produced it is missing the feature: --features ...,drm,drm-wake '
            '(or pass --no-drm)')
    # And the WAKE half: get_features enables `drm-wake` with `drm`, and the dlopen marker above
    # does not tell them apart -- `--features drm` alone carries it and has no wake code at all.
    if not any(_carries_drmtap_marker(p, DRMTAP_WAKE_MARKER) for p in binaries):
        raise Exception(
            f'the build enabled drm but the staged binary has no {DRMTAP_WAKE_MARKER.decode()} '
            f'marker in {binaries or "any staged binary"}, so it was built without `drm-wake`; '
            'the cargo line that produced it is missing the feature: --features ...,drm,drm-wake')


def build_deb_from_folder(version, binary_folder):
    os.chdir('flutter')
    system2('mkdir -p tmpdeb/usr/bin/')
    system2('mkdir -p tmpdeb/usr/share/biltekdesk')
    system2('mkdir -p tmpdeb/usr/share/biltekdesk/files/systemd/')
    system2('mkdir -p tmpdeb/usr/share/icons/hicolor/256x256/apps/')
    system2('mkdir -p tmpdeb/usr/share/icons/hicolor/scalable/apps/')
    system2('mkdir -p tmpdeb/usr/share/applications/')
    system2('mkdir -p tmpdeb/usr/share/polkit-1/actions')
    system2('rm tmpdeb/usr/bin/biltekdesk || true')
    system2(
        f'cp -r ../{binary_folder}/* tmpdeb/usr/share/biltekdesk/')
    system2(
        'cp ../res/biltekdesk.service tmpdeb/usr/share/biltekdesk/files/systemd/')
    system2(
        'cp ../res/128x128@2x.png tmpdeb/usr/share/icons/hicolor/256x256/apps/biltekdesk.png')
    system2(
        'cp ../res/scalable.svg tmpdeb/usr/share/icons/hicolor/scalable/apps/biltekdesk.svg')
    system2(
        'cp ../res/biltekdesk.desktop tmpdeb/usr/share/applications/biltekdesk.desktop')
    system2(
        'cp ../res/biltekdesk-link.desktop tmpdeb/usr/share/applications/biltekdesk-link.desktop')
    system2(
        "echo \"#!/bin/sh\" >> tmpdeb/usr/share/biltekdesk/files/polkit && chmod a+x tmpdeb/usr/share/biltekdesk/files/polkit")
    # Where the capture library comes from for a `--package <folder>` drm build. Two shapes are
    # supported, because two exist in practice: a bundle that already carries libdrmtap.so.0.*
    # (someone staged it, e.g. a CI artifact), and a plain bundle, which is what every build path
    # here actually produces -- the flutter deb builds the library straight into the staged deb, so
    # nothing ever puts it inside the bundle folder.
    bundled_glob = glob.glob('tmpdeb/usr/share/biltekdesk/libdrmtap.so.0.*')
    bundle_carries_so = any(os.path.isfile(p) and not os.path.islink(p) for p in bundled_glob)
    # `--package` compiles nothing, so only the staged binary knows whether it is a drm build; a
    # Sciter or --no-drm bundle must not get libdrmtap.
    want_drm = any(_carries_drmtap_marker(p)
                   for p in glob.glob('tmpdeb/usr/share/biltekdesk/lib/libbd.so')
                   + glob.glob('tmpdeb/usr/share/biltekdesk/biltekdesk') if os.path.isfile(p))
    if bundle_carries_so and not want_drm:
        raise Exception(
            'the staged bundle carries libdrmtap.so.0.* but the binary is not a drm build')
    if want_drm:
        # The dlopen marker decided want_drm; this also asserts the drm-wake half.
        assert_staged_binary_is_drm()
        if bundle_carries_so:
            so = _single_real_so(bundled_glob, 'the staged drm bundle')
            # The THIRD artifact source, and the last one that was missing the check: --package
            # takes the .so straight out of a bundle somebody else produced, so it has the same
            # exposure as DRMTAP_PREBUILT_DIR (see the comment on that branch). A CPU-only stub
            # would ship, the loader would accept it, and capture would degrade to PipeWire
            # without a word. A bundle produced before the helper was disabled is caught here too,
            # which is the point: it must not be repackaged into a deb.
            _assert_so_has_egl(so)
            _assert_so_has_no_helper(so)
            stage_libdrmtap_into_deb(so)
            system2(f'rm -f "{so}"')
            system2('rm -f tmpdeb/usr/share/biltekdesk/libdrmtap.so tmpdeb/usr/share/biltekdesk/libdrmtap.so.0')
        else:
            # Build it here, exactly as the flutter deb path does (build_libdrmtap_so asserts the
            # EGL backend itself). The library is independent of the staged binary.
            stage_libdrmtap_into_deb(build_libdrmtap_so())
    system2('mkdir -p tmpdeb/DEBIAN')
    generate_control_file(version)
    system2('cp -a ../res/DEBIAN/* tmpdeb/DEBIAN/')
    md5_file_folder("tmpdeb/")
    system2('dpkg-deb -b tmpdeb biltekdesk.deb;')

    system2('/bin/rm -rf tmpdeb/')
    system2('/bin/rm -rf ../res/DEBIAN/control')
    if workflow:
        move_file('biltekdesk.deb', f'../biltekdesk{pub_name}.deb')
    else:
        move_file('biltekdesk.deb', f'../biltekdesk-{version}{pub_name}.deb')
    os.chdir("..")


def build_flutter_dmg(version, features):
    if not skip_cargo:
        # set minimum osx build target, now is 10.14, which is the same as the flutter xcode project
        cmd = f'MACOSX_DEPLOYMENT_TARGET=10.14 cargo build --locked --features {features}'
        if include_debug:
            system2(cmd)
        system2(
            f'{cmd} --release')
    # copy dylib
    system2(
        "cp target/release/liblibbd.dylib target/release/libbd.dylib")
    os.chdir('flutter')
    mac_cmd = "flutter build macos --dart-define-from-file=../.env"
    if publisher:
        mac_cmd += " --dart-define=PUBLISHER_BUILD=1"
    system2(f'{mac_cmd} --release')
    # cargo builds a single-arch dylib for the host; restrict Xcode to the same arch
    # so the universal-by-default ARCHS_STANDARD doesn't try to link a missing slice.
    # FLUTTER_XCODE_* env vars are forwarded to xcodebuild as build settings.
    mac_arch = 'arm64' if platform.machine().lower() in ('arm64', 'aarch64') else 'x86_64'
    mac_cmd = "flutter build macos --dart-define-from-file=../.env"
    if publisher:
        mac_cmd += " --dart-define=PUBLISHER_BUILD=1"
    system2(
        f'FLUTTER_XCODE_ARCHS={mac_arch} FLUTTER_XCODE_ONLY_ACTIVE_ARCH=YES {mac_cmd} --release')
    system2('cp -rf ../target/release/service ./build/macos/Build/Products/Release/BiltekDesk.app/Contents/MacOS/')
    '''
    system2(
        "create-dmg --volname \"BiltekDesk Installer\" --window-pos 200 120 --window-size 800 400 --icon-size 100 --app-drop-link 600 185 --icon BiltekDesk.app 200 190 --hide-extension BiltekDesk.app biltekdesk.dmg ./build/macos/Build/Products/Release/BiltekDesk.app")
    move_file("biltekdesk.dmg", f"../biltekdesk{get_version_str(version)}{pub_name}.dmg")
    '''
    os.chdir("..")


def build_flutter_arch_manjaro(version, features):
    if not skip_cargo:
        cmd = f'cargo build --locked --features {features} --lib --release'
        if include_debug:
            system2(cmd)
        system2(f'{cmd} --release')
    ffi_bindgen_function_refactor()
    os.chdir('flutter')
    manjaro_cmd = "flutter build linux --dart-define-from-file=../.env"
    if publisher:
        manjaro_cmd += " --dart-define=PUBLISHER_BUILD=1"
    system2(f'{manjaro_cmd} --release')
    system2(f'strip {flutter_build_dir}/lib/libbd.so')
    if 'drm' in features.split(','):
        build_libdrmtap_so()
    os.chdir('../res')
    system2('HBB=`pwd`/.. FLUTTER=1 makepkg -f')


def copy_additional_build_files():
    copy_tree("additional-build-files", flutter_build_dir_2)
    if not enable_printer:
        shutil.rmtree(os.path.join(flutter_build_dir_2, "drivers"), ignore_errors=True)
    for root, dirs, files in os.walk(flutter_build_dir_2):
        for file in files:
            if file == ".gitignore" or file.endswith('.vbs'):
                os.remove(os.path.join(root, file))

def reset_msi_component_file(file_name, start_block, end_block):
    with open(file_name, "r", encoding="utf-8") as f:
        content = f.read()

    # Sadece yatay whitespace yakala (\n olmadan)
    indent_match = re.search(rf'^([ \t]*)<!--\${re.escape(end_block)}\$-->', content, flags=re.MULTILINE)
    indent = indent_match.group(1) if indent_match else ""

    pattern = rf'<!--\${re.escape(start_block)}\$-->.*?<!--\${re.escape(end_block)}\$-->'
    replacement = f'<!--${start_block}$-->\n{indent}<!--${end_block}$-->'

    content = re.sub(pattern, replacement, content, flags=re.DOTALL)

    with open(file_name, "w", encoding="utf-8") as f:
        f.write(content)
def reset_msi_components():
    reset_msi_component_file('Package/Components/BiltekDesk.wxs', 'AutoComonentStart', 'AutoComponentEnd')
    reset_msi_component_file('Package/Components/Regs.wxs', 'InstallStateStart', 'InstallStateEnd')
    reset_msi_component_file('Package/Fragments/AddRemoveProperties.wxs', 'ArpStart', 'ArpEnd')
    reset_msi_component_file('Package/Fragments/Upgrades.wxs', 'UpgradeStart', 'UpgradeEnd')
    reset_msi_component_file('Package/Includes.wxi', 'PreVarsStart', 'PreVarsEnd')

def copy_dylib_virtual_display():
    dylib_file_name =  "dylib_virtual_display.dll"
    src = next((p for p in (
        f'target/release/{dylib_file_name}',
        f'target/release/deps/{dylib_file_name}',
    ) if os.path.exists(p)), None)
    if src is None:
        raise FileNotFoundError(f'{dylib_file_name} not found under target/release')
    shutil.copy2(src, flutter_build_dir_2)

def build_flutter_windows(version, features, skip_portable_pack, msi, run):
    if msi and run is None:
        os.chdir('res/msi')
        reset_msi_components()
        os.chdir('../../')
    if not skip_cargo:
        cmd = f'cargo build --locked --features {features} --lib'
        if include_debug:
            system2(cmd)
            if not os.path.exists("target/debug/libbd.dll"):
                print("cargo debug build failed, please check rust source code.")
                exit(-1)
        system2(f'{cmd} --release')
        if not os.path.exists("target/release/libbd.dll"):
            print("cargo release build failed, please check rust source code.")
            exit(-1)
    
    if run is not None:
        os.makedirs(flutter_build_dir_2, exist_ok=True)
        
        copy_dylib_virtual_display()
        copy_additional_build_files()
        os.chdir('flutter')
        flutter_cmd = "flutter run"
        if run == "default":
            pass
        else:
            flutter_cmd += f" -d \"{run}\""
        flutter_cmd += " --dart-define-from-file=../.env"
        if publisher:
            flutter_cmd += " --dart-define=PUBLISHER_BUILD=1"
        system2(flutter_cmd)
        return
    os.chdir('flutter')
    flutter_cmd = "flutter build windows --dart-define-from-file=../.env"
    if msi:
        flutter_cmd += ' --dart-define=MSI_BUILD=1'
    if publisher:
        flutter_cmd += " --dart-define=PUBLISHER_BUILD=1"
    flutter_cmd += ' --release'
    system2(flutter_cmd)
    os.chdir('..')
    copy_dylib_virtual_display()
    copy_additional_build_files()

    sign_all(flutter_build_dir_2)
    # sign_windows(f'{flutter_build_dir_2}/{app_name_l}.exe')
    if msi:
        try:
            shutil.rmtree("biltekdesk", ignore_errors=True)
            shutil.copytree(flutter_build_dir_2, "biltekdesk", dirs_exist_ok=True)
            os.chdir('res/msi')
            reset_msi_components()
            system2('python preprocess.py --arp -d ../../biltekdesk')
            system2('nuget restore msi.sln')
            system2('msbuild CustomActions/CustomActions.vcxproj -p:Configuration=Release -p:Platform=x64 /p:TargetVersion=Windows10')
            sign_windows("CustomActions/x64/Release/CustomActions.dll")
            enable_printer_flag = "1" if enable_printer else "0"
            system2(f'msbuild msi.sln -p:Configuration=Release -p:Platform=x64 /p:TargetVersion=Windows10 /p:EnablePrinter={enable_printer_flag}')
            reset_msi_components()
            os.chdir('../../')
            msi_release_path = f'{os.path.abspath(os.curdir)}/res/msi/Package/bin/x64/Release'
            for root, dirs, files in os.walk(msi_release_path):
                for dir in dirs:
                    msi_lang_release = os.path.join(msi_release_path, dir)
                    msi_file = os.path.join(msi_lang_release, "Package.msi")
                    if os.path.exists(msi_file):
                        new_file = f'biltekdesk{get_version_str(version)}-{os.path.basename(msi_lang_release)}{pub_name}.msi'
                        move_file(msi_file, new_file)
                        sign_windows(f'{os.path.abspath(os.curdir)}/{new_file}')
                        print(f'output location: {os.path.abspath(os.curdir)}/{new_file}')
                            
            return
        except Exception as e:
            reset_msi_components()
            raise e

    if skip_portable_pack:
        return
    
    os.chdir('libs/portable')
    system2('pip3 install -r requirements.txt')
    system2(
        f'{python_cmd} ./generate.py -f ../../{flutter_build_dir_2} -o . -e ../../{flutter_build_dir_2}/{app_name_l}.exe')
    os.chdir('../..')
    portable_name = f'{app_name_l}_portable{pub_name}.exe'
    exe_name = f'./{app_name_l}{get_version_str(version)}{pub_name}.exe'
    move_file(f'./target/release/biltekdesk-portable-packer.exe', f'./{portable_name}')

    print(
        f'output location: {os.path.abspath(os.curdir)}/{portable_name}')
    move_file(f'./{portable_name}', f'./{exe_name}')
    print(
        f'output location: {os.path.abspath(os.curdir)}/{exe_name}')
    sign_windows(f'{os.path.abspath(os.curdir)}/{exe_name}')

def build_flutter_android_deps():
    print("Printing Android Arm64 dependencies")
    if include_debug:
        system2("./flutter/ndk_arm64.sh debug")
    system2("./flutter/ndk_arm64.sh release")

    print("Printing Android Armeabi dependencies")
    if include_debug:
        system2("./flutter/ndk_arm.sh debug")
    system2("./flutter/ndk_arm.sh release")

    print("Printing Android x64 dependencies")
    if include_debug:
        system2("./flutter/ndk_x64.sh debug")
    system2("./flutter/ndk_x64.sh release")

    #print("Printing Android x86 dependencies")
    #if include_debug:
    #    system2("./flutter/ndk_x86.sh debug")
    #system2("./flutter/ndk_x86.sh release")

def build_flutter_android_cmd(type, split_per_abi):
    print(type)
    cmd = f"flutter build {type}"
    if split_per_abi:
        cmd += " --split-per-abi"
    cmd += " --target-platform  android-arm64,android-arm,android-x64 --release --obfuscate"
    if type == "appbundle":
        cmd += " --dart-define=GOOGLE_PLAY_BUILD=1"
    cmd +=" --dart-define-from-file=../.env"
    if publisher:
        cmd += " --dart-define=PUBLISHER_BUILD=1"
    cmd += " --split-debug-info ./split-debug-info"
    return cmd

def copy_flutter_android_res(version, architecture):
    destApk = f"{app_name_l}{get_version_str(version)}-{architecture}-release{pub_name}.apk"
    print(
    f'output location: {os.path.abspath(os.curdir)}/{destApk}')
    
    move_file(f'./flutter/build/app/outputs/flutter-apk/app-{architecture}-release.apk', f'./{destApk}')

def build_flutter_android(version, type, split_per_abi):
    file = ""
    arm64v8 = "flutter/android/app/src/main/jniLibs/arm64-v8a/libbd.so"
    if not os.path.isfile(arm64v8):
        file = arm64v8
    if len(file) > 0:
        print(f"{file} is not exists! Please build android arm64-v8a package.")
        return
    armeabiv7a = "flutter/android/app/src/main/jniLibs/armeabi-v7a/libbd.so"
    if not os.path.isfile(armeabiv7a):
        file = armeabiv7a
    if len(file) > 0:
        print(f"{file} is not exists! Please build android armeabi-v7a package.")
        return
    os.chdir('flutter')
    if type == "apk":
        system2(build_flutter_android_cmd("apk", split_per_abi))
        os.chdir('..')

        if split_per_abi:
            copy_flutter_android_res(version, "arm64-v8a")
            copy_flutter_android_res(version, "armeabi-v7a")
            copy_flutter_android_res(version, "x86_64")
        else:
            releaseApk = f"{app_name_l}{get_version_str(version)}-release{pub_name}.apk"
            print(
            f'output location: {os.path.abspath(os.curdir)}/{releaseApk}')
            move_file(f'./flutter/build/app/outputs/flutter-apk/app-release.apk', f'./{releaseApk}')
           
    elif type == "bundle":
        system2(build_flutter_android_cmd("appbundle", False))
        os.chdir('..')
        bundleApk = f"{app_name_l}{get_version_str(version)}-release{pub_name}.aab"
        print(
        f'output location: {os.path.abspath(os.curdir)}/{bundleApk}')
        move_file(f'./flutter/build/app/outputs/bundle/release/app-release.aab', f'./{bundleApk}')
    else:
        print("Build type not specified. Please --apk or --apk --bundle and add --split-per-abi for smaller size splitted (does not work with --bundle)")
        return

def sign_windows(exe_name):
    pfx = os.getenv("SIGN_EXE_PFX_LOCATION")
    pa = os.getenv("SIGN_EXE_PFX_PASSWORD")
    if pfx and pa:
        # https://certera.com/kb/tutorial-guide-for-safenet-authentication-client-for-code-signing/
        print(f'Signing file {exe_name}')
        system2( f'signtool sign /f "{pfx}" /p "{pa}" /tr http://timestamp.digicert.com /td sha256 /fd sha256 {exe_name}')
    else:
        print('Not signed. Missing SIGN_EXE_PFX_LOCATION or SIGN_EXE_PFX_PASSWORD environment')

def sign_all(directory):
    for root, dirs, files in os.walk(directory):
        for file in files:
            if file.lower().endswith(('.exe', '.dll')):
                file_path = os.path.join(root, file)
                sign_windows(file_path)

def print_not_linux_error():
    print("You must be on linux to build this package.")

def check_deb_build_file(package, version) -> bool:
    isBuildFlutter = False
    if os.path.isfile(f'{package}/biltekdesk.deb'):
        isBuildFlutter = True
    elif workflow and os.path.isfile('biltekdesk.deb'):
        system2(f'cp -a biltekdesk.deb {package}/biltekdesk.deb')
        print(f'Copied biltekdesk.deb to {package}/biltekdesk.deb')
        isBuildFlutter = True
    elif not workflow and os.path.isfile('biltekdesk-%s.deb' % version):
        system2(f'cp -a biltekdesk-%s.deb {package}/biltekdesk.deb' % version)
        print(f'Copied biltekdesk-%s.deb to {package}/biltekdesk.deb' % version)
        isBuildFlutter = True
    if not isBuildFlutter:
        if workflow:
            print(f'biltekdesk.deb or {package}/biltekdesk.deb file not found please build with "python3 build.py --flutter" first')
        else:
            print(f'biltekdesk-%s.deb or {package}/biltekdesk.deb file not found please build with "python3 build.py --flutter" first' % version)
    return isBuildFlutter

def check_pyenv():
    install_pyenv = """
    You should install pyenv & python with:
    curl https://pyenv.run | bash
    export PYENV_ROOT="$HOME/.pyenv"
    [[ -d $PYENV_ROOT/bin ]] && export PATH="$PYENV_ROOT/bin:$PATH"
    eval "$(pyenv init -)"
    pyenv install 3.10.11
    pyenv global 3.10.11

    Check README.md for details
    """
    if shutil.which("pyenv") is None:
        return False, f"pyenv not found. {install_pyenv}"
    
    # 2. Çalışıyor mu
    try:
        result = subprocess.run(["pyenv", "--version"], capture_output=True, text=True)
        if result.returncode == 0:
            return True, result.stdout.strip()
        return False, f"pyenv not working. {install_pyenv}"
    except Exception as e:
        return False, str(f"{e}\n{install_pyenv}")

def main():
    global skip_cargo, include_debug, workflow, publisher, pub_name
    parser = make_parser()
    args = parser.parse_args()

    # Before anything with a side effect: this is a query, and a caller uses it to build the very
    # binary it will then package. `get_features` stays the single definition of what a flag
    # combination means; a caller that hardcodes the list instead is one edit away from compiling
    # something other than what it ships.
    if args.print_features:
        # stdout carries the list and nothing else, so a caller can use it directly in a command
        # substitution. `get_features` prints a human-readable line of its own; send that to stderr
        # for this call rather than silencing it, which would change what every other path prints.
        with contextlib.redirect_stdout(sys.stderr):
            feats = ','.join(get_features(args))
        print(feats)
        return

    if args.test:
        print("This is a test")
        return
    if os.path.exists(exe_path):
        os.unlink(exe_path)
    if os.path.isfile('/usr/bin/pacman'):
        system2('git checkout src/ui/common.tis')
    version = get_version()
    features = ','.join(get_features(args))
    flutter = args.flutter
    flatpak = args.flatpak
    appimage = args.appimage
    if not flutter and not flatpak and not appimage:
        system2(f'{python_cmd} res/inline-sciter.py')
    if flutter and flatpak:
        print("You can't use both --flutter and --flatpak at the same time")
        return
    if flutter and appimage:
        print("You can't use both --flutter and --appimage at the same time")
    
    if flatpak and appimage:
        print("You can't use both --flatpak and --appimage at the same time")

    if args.skip_cargo or args.apk or args.bundle:
        skip_cargo = True
    if args.workflow:
        workflow = True
    if args.publisher:
        publisher = True
        pub_name = "-publisher"
    if args.debug:
        include_debug = True
    if args.android_deps:
        if not platform_check("linux"):
            print("You can build android dependencies only in linux. Other platforms is not supported yet.")
            return
        if flutter:
            build_flutter_android_deps()
        else:
            print("Android version only works with flutter. So --android-deps should be used with --flutter")
        return
    if args.apk and flutter:
        build_flutter_android(version, type= "bundle" if args.bundle else "apk", split_per_abi= args.split_per_abi)
        return
    if args.apk and not flutter:
        print("Android builds only supported with --flutter flag")
        return
    if args.bundle:
        if args.split_per_abi:
            print("You should use --apk --bundle --split-per-abi")
        else:
            print("You should use --apk --bundle")
        return
    elif args.split_per_abi:
        print("You should use --apk --split-per-abi")
        return
    portable = args.portable
    run = args.run
    if not flutter and run is not None:
        print("--run only supported with --flutter")
        return
    msi = args.msi
    if not windows and msi:
        print("You can't use --msi outside of windows")
        return
    if portable and msi:
        print("You can't use --msi and --portable at the same time")
        return
    package = args.package
    if package:
        build_deb_from_folder(version, package)
        return
    res_dir = 'resources'
    external_resources(flutter, args, res_dir)
    if windows:
        if flatpak or appimage:
            print_not_linux_error()
            return
        # build virtual display dynamic library
        os.chdir('libs/virtual_display/dylib')
        if include_debug:
            system2('cargo build --locked')
        system2('cargo build --locked --release')
        os.chdir('../../..')

        if flutter:
            build_flutter_windows(version, features, args.skip_portable_pack, msi, run)
            return
        if msi:
            print("--msi only supported with --flutter")
            return
        cmd = f'cargo build --locked --features {features}'
        if include_debug:
            system2(cmd)
            # system2('upx.exe target/release/biltekdesk.exe')
            system2(f'mv target/debug/{app_name_l}.exe target/debug/{app_name}.exe')
        system2(f'{cmd} --release')
        # system2('upx.exe target/release/biltekdesk.exe')
        system2(f'mv target/release/{app_name_l}.exe target/release/{app_name}.exe')
        sign_windows("target\\release\\biltekdesk.exe")
        os.makedirs(res_dir, exist_ok=True)
        system2(
            f'cp -rf target/release/BiltekDesk.exe {res_dir}')
        os.chdir('libs/portable')
        system2('pip3 install -r requirements.txt')
        system2(
            f'{python_cmd} ./generate.py -f ../../{res_dir} -o . -e ../../{res_dir}/biltekdesk{get_version_str(version)}-win7-install.exe')
        system2(f'mv ../../{res_dir}/biltekdesk{get_version_str(version)}-win7-install.exe ../..')
    elif os.path.isfile('/usr/bin/pacman'):
        if flatpak or appimage:
            print_not_linux_error()
            return
        # pacman -S -needed base-devel
        system2("sed -i 's/pkgver=.*/pkgver=%s/g' res/PKGBUILD" % version)
        if flutter:
            build_flutter_arch_manjaro(version, features)
        else:
            cmd = f'cargo build --locked --release --features {features}'
            if include_debug:
                system2(cmd)

            system2(f'{cmd} --release')
            system2('git checkout src/ui/common.tis')
            system2('strip target/release/biltekdesk')
            system2('ln -s res/pacman_install && ln -s res/PKGBUILD')
            system2('HBB=`pwd` makepkg -f')
        if workflow:
            system2('mv biltekdesk-0-x86_64.pkg.tar.zst biltekdesk-manjaro-arch.pkg.tar.zst')
        else:
            system2('mv biltekdesk-%s-0-x86_64.pkg.tar.zst biltekdesk-%s-manjaro-arch.pkg.tar.zst' % (version, version))
        # pacman -U ./biltekdesk.pkg.tar.zst
    elif os.path.isfile('/usr/bin/yum'):
        if flatpak or appimage:
            print_not_linux_error()
            return
        cmd = f'cargo build --locked --features {features}'
        if include_debug:
            system2(cmd)
        system2(f'{cmd} --release')
        system2('strip target/release/biltekdesk')
        system2(
            "sed -i 's/Version:    .*/Version:    %s/g' res/rpm.spec" % version)
        system2('HBB=`pwd` rpmbuild -ba res/rpm.spec')
        if workflow:
            system2('mv $HOME/rpmbuild/RPMS/x86_64/biltekdesk-0.x86_64.rpm ./biltekdesk-fedora28-centos8.rpm')
        else:
            system2('mv $HOME/rpmbuild/RPMS/x86_64/biltekdesk-%s-0.x86_64.rpm ./biltekdesk-%s-fedora28-centos8.rpm' % (version, version))
        # yum localinstall biltekdesk.rpm
    elif os.path.isfile('/usr/bin/zypper'):
        if flatpak or appimage:
            print_not_linux_error()
            return
        cmd = f'cargo build --locked --features {features}'
        if include_debug: 
            system2(cmd)
        system2(f'{cmd} --release')
        system2('strip target/release/biltekdesk')
        system2(
            "sed -i 's/Version:    .*/Version:    %s/g' res/rpm-suse.spec" % version)
        system2('HBB=`pwd` rpmbuild -ba res/rpm-suse.spec')
        if workflow:
            system2('mv $HOME/rpmbuild/RPMS/x86_64/biltekdesk-0.x86_64.rpm ./biltekdesk-suse.rpm')
        else:
            system2('mv $HOME/rpmbuild/RPMS/x86_64/biltekdesk-%s-0.x86_64.rpm ./biltekdesk-%s-suse.rpm' % (version, version))
        # yum localinstall biltekdesk.rpm
    else:
        if flutter and flatpak:
            print("You can't use both --flutter and --flatpak at the same time")
            return
        if flutter and appimage:
            print("You can't use both --flutter and --appimage at the same time")
            return

        if flutter:
            if osx:
                build_flutter_dmg(version, features)
                pass
            else:
                # system2(
                #     'mv target/release/bundle/deb/biltekdesk*.deb ./flutter/biltekdesk.deb')
                build_flutter_deb(version, features)
        else:
            if not flatpak and not appimage:
                system2('cargo --locked bundle --release --features ' + features)
            if osx:
                if flatpak or appimage:
                    print_not_linux_error()
                    return
                system2(
                    'strip target/release/bundle/osx/BiltekDesk.app/Contents/MacOS/biltekdesk')
                system2(
                    'cp libsciter.dylib target/release/bundle/osx/BiltekDesk.app/Contents/MacOS/')
                # https://github.com/sindresorhus/create-dmg
                system2('/bin/rm -rf *.dmg')
                pa = os.environ.get('P')
                if pa:
                    system2('''
    # buggy: rcodesign sign ... path/*, have to sign one by one
    # install rcodesign via cargo install apple-codesign
    #rcodesign sign --p12-file ~/.p12/biltekdesk-developer-id.p12 --p12-password-file ~/.p12/.cert-pass --code-signature-flags runtime ./target/release/bundle/osx/BiltekDesk.app/Contents/MacOS/biltekdesk
    #rcodesign sign --p12-file ~/.p12/biltekdesk-developer-id.p12 --p12-password-file ~/.p12/.cert-pass --code-signature-flags runtime ./target/release/bundle/osx/BiltekDesk.app/Contents/MacOS/libsciter.dylib
    #rcodesign sign --p12-file ~/.p12/biltekdesk-developer-id.p12 --p12-password-file ~/.p12/.cert-pass --code-signature-flags runtime ./target/release/bundle/osx/BiltekDesk.app
    # goto "Keychain Access" -> "My Certificates" for below id which starts with "Developer ID Application:"
    codesign -s "Developer ID Application: {0}" --force --options runtime  ./target/release/bundle/osx/BiltekDesk.app/Contents/MacOS/*
    codesign -s "Developer ID Application: {0}" --force --options runtime  ./target/release/bundle/osx/BiltekDesk.app
    '''.format(pa))
                if workflow:
                    system2('create-dmg "BiltekDesk Temp.dmg" "target/release/bundle/osx/BiltekDesk.app"')
                    move_file('BiltekDesk Temp.dmg', f'biltekdesk{pub_name}.dmg')
                else:
                    system2('create-dmg "BiltekDesk %s.dmg" "target/release/bundle/osx/BiltekDesk.app"' % version)
                    move_file('BiltekDesk %s.dmg' % version, f'biltekdesk-{version}{pub_name}.dmg')
                if pa:
                    system2('''
    # https://pyoxidizer.readthedocs.io/en/apple-codesign-0.14.0/apple_codesign.html
    # https://pyoxidizer.readthedocs.io/en/stable/tugger_code_signing.html
    # https://developer.apple.com/developer-id/
    # goto xcode and login with apple id, manager certificates (Developer ID Application and/or Developer ID Installer) online there (only download and double click (install) cer file can not export p12 because no private key)
    #rcodesign sign --p12-file ~/.p12/biltekdesk-developer-id.p12 --p12-password-file ~/.p12/.cert-pass --code-signature-flags runtime ./biltekdesk-{1}.dmg
    codesign -s "Developer ID Application: {0}" --force --options runtime ./biltekdesk-{1}.dmg
    # https://appstoreconnect.apple.com/access/api
    # https://gregoryszorc.com/docs/apple-codesign/stable/apple_codesign_getting_started.html#apple-codesign-app-store-connect-api-key
    # p8 file is generated when you generate api key (can download only once)
    rcodesign notary-submit --api-key-path ../.p12/api-key.json  --staple biltekdesk-{1}.dmg
    # verify:  spctl -a -t exec -v /Applications/BiltekDesk.app
    '''.format(pa, version))
                else:
                    print('Not signed')
            else:
                if flatpak:
                    if not check_deb_build_file("flatpak", version):
                        return
                    system2('sudo -v')
                    print('Cloning required repositories')
                    if os.path.exists('flatpak/repo/shared-modules'):
                        os.chdir('flatpak/repo/shared-modules')
                        system2('git pull origin master')
                    else:
                        if not os.path.exists('flatpak/repo'):
                            system2('mkdir -m 777 flatpak/repo')
                        os.chdir('flatpak/repo')
                        system2('git clone https://github.com/flathub/shared-modules.git')
                        os.chdir('shared-modules')
                    system2('git reset --hard 8c3f3cf')
                    os.chdir('../../')
                    print('Installing flatpak')
                    system2('sudo apt install flatpak flatpak-builder libarchive-tools')
                    system2('sudo flatpak remote-add --if-not-exists flathub https://flathub.org/repo/flathub.flatpakrepo')
                    system2('sudo flatpak install --noninteractive -y flathub org.freedesktop.Platform//24.08 org.freedesktop.Sdk//24.08')
                    system2('ostree init --mode=archive-z2 --repo=repo')
                    print('Build started')
                    system2('sudo flatpak-builder --repo=repo build biltekdesk.json --force-clean')
                    system2('sudo flatpak build-bundle repo biltekdesk.flatpak tr.com.biltekbilgisayar.desk')
                    os.chdir('..')
                    print('Build completed')
                    output = f'biltekdesk-{version}{pub_name}.flatpak'
                    if workflow:
                        output = f'biltekdesk{pub_name}.flatpak'
                    move_file('flatpak/biltekdesk.flatpak', output)
                    print(f'output location: {os.path.abspath(os.curdir)}/{output}')
                elif appimage:
                    if not check_deb_build_file("appimage", version):
                        return
                    system2('sudo -v')
                    system2('sudo apt install -y zsync libarchive-tools libfuse2')
                    python_cmd = "pyenv exec"
                    appimage_cmd = python_cmd + " appimage-builder"
                    appimage_args = ""
                    if workflow:
                        appimage_cmd = "appimage-builder"
                        python_cmd = "python -m"
                        appimage_args = "--skip-tests "
                    else:
                        pyenv_installed, pyenv_msg = check_pyenv()
                        if not pyenv_installed:
                            print(pyenv_msg)
                            return
                    system2(f'{python_cmd} pip install git+https://github.com/BiltekDesk/appimage-builder.git')
                    os.chdir("appimage")
                    system2(f'{appimage_cmd} {appimage_args}--recipe AppImageBuilder-aarch64.yml')
                    system2(f'{appimage_cmd} {appimage_args}--recipe AppImageBuilder-x86_64.yml')
                    os.chdir('..')
                    output1_1 = f'biltekdesk-{version}-aarch64{pub_name}.AppImage'
                    output1_2 = output1_1
                    output2_1 = f'biltekdesk-{version}-x86_64{pub_name}.AppImage'
                    output2_2 = output2_1
                    if workflow:
                        output1_2 = f'biltekdesk-aarch64{pub_name}.AppImage'
                        output2_2 = f'biltekdesk-x86_64{pub_name}.AppImage'
                    move_file(f'appimage/{output1_1}', output1_2)
                    move_file(f'appimage/{output2_1}', output2_2)
                    print(f'aarch64 output location: {os.path.abspath(os.curdir)}/{output1_2}')
                    print(f'x86_64 output location: {os.path.abspath(os.curdir)}/{output2_2}')
                    
                else:
                    # build deb package
                    system2(
                        'mv target/release/bundle/deb/biltekdesk*.deb ./biltekdesk.deb')
                    system2('dpkg-deb -R biltekdesk.deb tmpdeb')
                    system2('mkdir -p tmpdeb/usr/share/biltekdesk/files/systemd/')
                    system2('mkdir -p tmpdeb/usr/share/icons/hicolor/256x256/apps/')
                    system2('mkdir -p tmpdeb/usr/share/icons/hicolor/scalable/apps/')
                    system2(
                        'cp res/biltekdesk.service tmpdeb/usr/share/biltekdesk/files/systemd/')
                    system2(
                        'cp res/128x128@2x.png tmpdeb/usr/share/icons/hicolor/256x256/apps/biltekdesk.png')
                    system2(
                        'cp res/scalable.svg tmpdeb/usr/share/icons/hicolor/scalable/apps/biltekdesk.svg')
                    system2(
                        'cp res/biltekdesk.desktop tmpdeb/usr/share/applications/biltekdesk.desktop')
                    system2(
                        'cp res/biltekdesk-link.desktop tmpdeb/usr/share/applications/biltekdesk-link.desktop')
                    os.system('cp -a DEBIAN/* tmpdeb/DEBIAN/')
                    system2('strip tmpdeb/usr/bin/biltekdesk')
                    system2('mkdir -p tmpdeb/usr/share/biltekdesk')
                    system2('mv tmpdeb/usr/bin/biltekdesk tmpdeb/usr/share/biltekdesk/')
                    system2('cp libsciter-gtk.so tmpdeb/usr/share/biltekdesk/')
                    md5_file_folder("tmpdeb/")
                    system2('dpkg-deb -b tmpdeb biltekdesk.deb; /bin/rm -rf tmpdeb/')
                    if workflow:
                        deb_name = f"biltekdesk{pub_name}.deb"
                        print(f'output location: {os.path.abspath(os.curdir)}/{deb_name}')
                        move_file('biltekdesk.deb', deb_name)
                    else:
                        deb_name = f"biltekdesk-{version}{pub_name}.deb"
                        print(f'output location: {os.path.abspath(os.curdir)}/{deb_name}')
                        move_file('biltekdesk.deb', deb_name)


def md5_file(fn):
    md5 = hashlib.md5(open('tmpdeb/' + fn, 'rb').read()).hexdigest()
    system2('echo "%s  /%s" >> tmpdeb/DEBIAN/md5sums' % (md5, fn))

def md5_file_folder(base_dir):
    base_path = Path(base_dir)
    for file in base_path.rglob('*'):
        if file.is_file() and 'DEBIAN' not in file.parts:
            relative_path = file.relative_to(base_path)
            md5_file(str(relative_path))


if __name__ == "__main__":
    main()
