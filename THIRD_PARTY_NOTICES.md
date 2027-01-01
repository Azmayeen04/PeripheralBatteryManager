# Third-party notices

PBM's original source code and PBM-specific artwork are licensed under the MIT License in [`LICENSE`](LICENSE). Third-party software remains under its own licence; the PBM licence does not replace or extend those terms.

## PBM-created artwork

The following visual assets were created specifically for the PBM project with AI assistance during its development; no third-party icon pack was intentionally imported:

- `assets/device_icons.zip` (the device-category and colour/size variants)
- `assets/pbm.ico`
- `assets/pbm_icon.png`
- `assets/pbm_sidebar_mark.png`

The project maintainer applies the PBM MIT licence to these project assets. OpenAI's Terms of Use, effective 1 January 2026, state that as between the user and OpenAI, and to the extent permitted by applicable law, the user owns the Output and OpenAI assigns any rights it may have in that Output. The Terms also state that generated output may not be unique. This provenance note is not a guarantee that similar artwork does not exist elsewhere. See <https://openai.com/policies/terms-of-use/>.

## Runtime dependencies

The following packages are declared directly in `build/requirements-windows.txt` and are imported by the application:

| Package | Purpose | Licence | Notice |
|---|---|---|---|
| `hidapi` | Read-only HID access | BSD-style option selected from the upstream cython-hidapi licence choices | [`licenses/HIDAPI-BSD-style.txt`](licenses/HIDAPI-BSD-style.txt) |
| `pystray` | Windows system-tray icon and menu | GNU LGPL 3.0 | [`licenses/LGPL-3.0.txt`](licenses/LGPL-3.0.txt) and [`licenses/GPL-3.0.txt`](licenses/GPL-3.0.txt) |
| `Pillow` | Image rendering and tray icons | MIT-CMU | [`licenses/Pillow-MIT-CMU.txt`](licenses/Pillow-MIT-CMU.txt) |
| `winrt-runtime` and the pinned `winrt-Windows.*` projections | Windows media-session API | MIT | [`licenses/PyWinRT-MIT.txt`](licenses/PyWinRT-MIT.txt) |
| `six` | `pystray` compatibility dependency | MIT | [`licenses/six-MIT.txt`](licenses/six-MIT.txt) |

The cython-hidapi project explicitly offers a choice of three licences; PBM uses its BSD-style option. See <https://github.com/trezor/cython-hidapi> and its upstream `LICENSE.txt`.

`pystray` is distributed under LGPL 3.0. The complete LGPL and GPL texts are included above. PBM does not modify pystray. Before distributing a frozen Windows executable to the public, the maintainer must verify that the PyInstaller one-file packaging arrangement satisfies the LGPL's combined-work requirements, including recipients' ability to replace or relink the LGPL component where required. The availability of PBM's MIT-licensed source alone is not treated as proof of LGPL compliance.

## Build-only tooling

`PyInstaller` is used only to build the Windows executable; it is not a PBM runtime dependency. PyInstaller is GPL-2.0-or-later with a special exception for executables built from application source, and certain PyInstaller files use Apache 2.0. PyInstaller's own documentation states that its unmodified executable bundles may be distributed under the application's chosen licence, subject to the licences of bundled dependencies, and that PyInstaller's licence file need not accompany the resulting application. See <https://pyinstaller.org/en/stable/license.html>.

## Windows runtime and native components

The frozen executable also incorporates the selected CPython runtime and may include Tcl/Tk, Pillow codec libraries and other native components from the actual Windows wheels. Their exact versions and applicable notices depend on the interpreter and wheel files used for that build. The Windows builder therefore writes a build manifest beside the runtime ZIP. That manifest records the Python version, platform, requirements-file hash and resolved installed package metadata without including local usernames or absolute paths.

A complete public binary redistribution review is not finished until the actual Windows build manifest and frozen executable contents have been checked and all required Python, Tcl/Tk and native-library notices are included with the binary distribution. This restriction applies to distributing the frozen Windows binary, not to publishing PBM's MIT-licensed source repository. The source repository may remain public; do not publish the binary release until this review and the required Windows validation are complete.

## Sources

- OpenAI Terms of Use: <https://openai.com/policies/terms-of-use/>
- cython-hidapi licence choices: <https://github.com/trezor/cython-hidapi>
- pystray: <https://pypi.org/project/pystray/>
- Pillow: <https://pypi.org/project/Pillow/>
- PyWinRT: <https://github.com/pywinrt/pywinrt>
- six: <https://pypi.org/project/six/>
- PyInstaller licence: <https://pyinstaller.org/en/stable/license.html>

This file records the project's current dependency and asset understanding. It is not legal advice or a guarantee that every third-party binary component has been audited.
