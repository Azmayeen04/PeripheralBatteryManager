# Third-party notices

PBM includes third-party Python packages and visual assets. Their copyright and license terms remain with their respective authors. This file is an inventory, not a claim that every redistribution review is complete.

## Python dependencies

The Windows build dependencies are listed in `build/requirements-windows.txt`:

- PyInstaller
- hidapi
- pystray
- Pillow
- PyWinRT Windows.Foundation, Windows.Foundation.Collections, Windows.Storage.Streams and Windows.Media.Control projections, plus `winrt-runtime`

Most dependencies use version ranges; the PyWinRT packages are pinned. Before distributing a Windows build, record the exact resolved versions and verify the applicable license and notice requirements. Include any notices required by those packages in the distributed build.

## Visual assets

The following files are included in the repository and used by PBM:

- `assets/device_icons.zip`
- `assets/pbm.ico`
- `assets/pbm_icon.png`
- `assets/pbm_sidebar_mark.png`

Verify authorship, redistribution rights and attribution requirements for each asset and for the individual icons inside the archive. Do not assume that a future PBM project license will cover third-party assets.

## Repository and redistribution status

The repository should remain private until the dependency and asset reviews are complete and a project license has been selected. No `LICENSE` file is included because no license has been chosen. Without a license, default copyright rules apply; do not present PBM as open source or authorize reuse/distribution. See [GitHub's licensing guidance](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/licensing-a-repository).
