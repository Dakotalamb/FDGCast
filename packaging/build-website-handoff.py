"""Package one verified installer with same-host update metadata and website copy."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from forgecast import __version__
from forgecast.updates import MIN_OBS_VERSION

parser = argparse.ArgumentParser()
parser.add_argument('--installer', type=Path, required=True)
parser.add_argument('--out', type=Path, required=True)
args = parser.parse_args()
name = f'FDGCast-{__version__}-win-x64-setup.exe'
installer = args.installer.resolve()
if installer.name != name or not installer.is_file():
    raise SystemExit('Supply the matching successful Windows installer build: '+name)
with installer.open('rb') as source:
    if source.read(2) != b'MZ':
        raise SystemExit('Installer is not a Windows executable.')
    source.seek(0)
    checksum = hashlib.file_digest(source, 'sha256').hexdigest()
size = installer.stat().st_size
out = args.out.resolve()
folder = out / f'FDGCast-{__version__}-website-handoff'
if folder.exists():
    raise SystemExit('Use a fresh output directory; handoff already exists.')
release_path = f'fdgcast/releases/{__version__}'
release = folder / 'publish' / release_path
release.mkdir(parents=True)
shutil.copyfile(installer, release / name)
(release / 'SHA256SUMS.txt').write_text(checksum+'  '+name+'\n', encoding='utf-8')
manifest = json.loads((ROOT / 'docs/latest-release.example.json').read_text())
if manifest['version'] != __version__ or manifest['min_obs_version'] != MIN_OBS_VERSION:
    raise SystemExit('Manifest template and build requirements disagree.')
manifest.update(sha256=checksum, size_bytes=size)
feed = folder / 'publish/fdgcast/releases/latest.json'
feed.write_text(json.dumps(manifest, indent=2)+'\n', encoding='utf-8')
notes = (ROOT / f'docs/RELEASE_{__version__}.md').read_text()
(folder / 'RELEASE-NOTES.md').write_text(notes, encoding='utf-8')
brief = f'''# Website update: FDGCast {__version__}

Update the FDGCast page on the main website and the Hub. Preserve the existing design and unrelated content.

## Page copy — lead with Classic Preview Dock

**Headline: FDGCast {__version__} introduces Classic Preview Dock**

**Subheading: The familiar OBS preview, in a dock you can move.**

Prefer the regular OBS preview and editing controls? Classic Preview Dock puts that familiar editor inside a movable, resizable FDGCast dock. Float it onto another monitor or fit it into your OBS workspace. It is free and optional.

Feature highlights:

- Move and resize the preview dock to suit your workspace.
- Float it onto another monitor.
- Use OBS's familiar native source editing and right-click controls.
- Keep your choice of layout: uncheck the option to return the preview to its standard OBS position.

**How to enable:** OBS → Tools → FDGCast: Classic Preview Dock.

**Download badge: Windows x64 · Requires OBS Studio {MIN_OBS_VERSION}+**

Tested with OBS 32.2.2 and 33.0.0. Do not label this package simply “OBS 32+” or imply that OBS 32.0/32.1 is supported.

Make Classic Preview Dock the hero/headline feature of this release. Put the following maintenance changes underneath it:

- Corrected preview rendering when docking, floating or restoring the editor.
- FDGCast Control can shrink; its contents scroll when space is limited.
- Improved OBS WebSocket recovery and clearer disconnect diagnostics.
- Compatibility-aware update notices check the connected OBS version before enabling download links.

Close OBS and Companion before installing. Saved settings are preserved. Use a release section with anchor `release-{__version__.replace('.', '-')}` on `/fdgcast` for the changelog link in the manifest.

## Upload and feed order

1. Upload the contents of `publish/` to the public document root of **hub.forgeddestinygaming.com**, preserving all paths.
2. Verify `https://hub.forgeddestinygaming.com/{release_path}/{name}` returns the EXE directly without login. The file must be {size:,} bytes and match SHA-256 `{checksum}`.
3. Add the release copy/anchor to the Hub page, then make the main site's download button point to that same Hub URL. Put “Requires OBS {MIN_OBS_VERSION}+ · Windows x64” beside both download buttons.
4. Only after the installer and changelog are live, publish `publish/fdgcast/releases/latest.json` to `https://hub.forgeddestinygaming.com/fdgcast/releases/latest.json`. It must return HTTP 200 and `application/json`, without authentication or redirects. Use `Cache-Control: no-cache`.
5. Remove outdated “OBS 30+”/“OBS 32+” wording for this package. Keep old versioned download files available; change only the current release pointer and current page copy.

The metadata includes the exact version, required OBS version, tested versions, checksum, file size, same-host download path and changelog path. Relative links resolve against the paired Hub. If the site serves a different path, update the manifest and page links together and keep them on the Hub hostname.

## Compatibility caveat for existing installs

FDGCast **1.0.11 and later** enforce the OBS compatibility decision in their update UI. Already-installed older updaters ignore the new fields. Therefore the explicit OBS requirement must remain at the beginning of the plain-text notes and beside the website download button. This archive does not modify a live website or existing clients, and does not create a public GitHub release. Do not substitute a GitHub release URL unless that release and asset actually exist.

## Verification

- Downloaded installer size and SHA-256 match the values above.
- Both sites show Windows x64, the current version and OBS {MIN_OBS_VERSION}+.
- Feed is public JSON with no redirect and points to the uploaded file.
- Changelog anchor resolves on the Hub page.
- With FDGCast 1.0.11+, older/unverified/disconnected OBS hides the download buttons; compatible OBS enables them for a newer release.
- Do not claim that every WebSocket disconnection cause is resolved. Describe recovery/diagnostic improvements.
'''
(folder / 'WEBSITE-HANDOFF.md').write_text(brief, encoding='utf-8')
archive = out / (folder.name+'.zip')
with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
    for path in sorted(folder.rglob('*')):
        if path.is_file(): z.write(path, path.relative_to(folder).as_posix())
print(json.dumps({'archive':str(archive),'installer_sha256':checksum,'installer_size':size,'version':__version__}))
