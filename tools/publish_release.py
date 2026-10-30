"""Build one explicitly tagged package; no PyPI and no project dependency install."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tomllib

ROOT = Path(__file__).resolve().parents[1]
CORE = True
TAG = os.environ['GITHUB_REF_NAME']
PACKAGES = ('fastsim-plugin-record', 'fastsim-plugin-replay', 'fastsim-recording-format')
if CORE:
    assert TAG.startswith('v0.1.0a'), 'unsupported Core release tag'
    package, version, directory = 'fastsim', TAG[1:], ROOT
else:
    matches = [(p, TAG[len(p)+2:]) for p in PACKAGES if TAG.startswith(p+'-v')]
    assert len(matches) == 1, 'unsupported package release tag'
    package, version = matches[0]
    directory = ROOT/'packages'/package
project = tomllib.loads((directory/'pyproject.toml').read_text())['project']
assert project['name'] == package and project['version'] == version, 'tag/version mismatch'
def run(*args, **kwargs):
    return subprocess.run(args, check=True, cwd=ROOT, text=True, **kwargs)
out = ROOT/'release-dist'/package
out.mkdir(parents=True)
run('python','-m','build','--no-isolation','--outdir',str(out),str(directory))
assets = sorted(p for p in out.iterdir() if p.suffix in ('.whl','.gz'))
assert len(assets) == 2, 'expected exactly wheel and sdist'
hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in assets}
checksums = out/'SHA256SUMS'
checksums.write_text(''.join(f'{digest}  {name}\n' for name,digest in hashes.items()))
notes = ROOT/'docs'/'release-fsr-appearance.md'
version_notes = ROOT/'docs'/('release-'+TAG+'.md')
if version_notes.is_file():
    notes = version_notes
run('gh','release','create',TAG,'--verify-tag','--title',package+' '+version,'--notes-file',str(notes),*[str(p) for p in assets],str(checksums))
remote = json.loads(run('gh','release','view',TAG,'--json','url,tagName,assets',capture_output=True).stdout)
assert {p.name for p in assets}.issubset({a['name'] for a in remote['assets']}), 'release assets missing'
# Verify remote bytes before publishing the SSH-readable receipt.
verify = out/'remote-check';verify.mkdir()
run('gh','release','download',TAG,'--dir',str(verify))
for name,digest in hashes.items():
    assert hashlib.sha256((verify/name).read_bytes()).hexdigest() == digest, 'uploaded asset digest mismatch'
commit = run('git','rev-parse','HEAD',capture_output=True).stdout.strip()
receipt = out/'receipt.json';receipt.write_text(json.dumps({'tag':TAG,'source_sha':commit,'release_url':remote['url'],'assets_sha256':hashes},indent=2)+'\n')
ref = 'refs/notes/releases/'+package
exists = subprocess.run(['git','ls-remote','--exit-code','origin',ref],cwd=ROOT,capture_output=True).returncode == 0
if exists:
    run('git','fetch','origin',ref+':'+ref)
run('git','config','user.name','github-actions[bot]')
run('git','config','user.email','41898282+github-actions[bot]@users.noreply.github.com')
run('git','notes','--ref='+ref,'add','-F',str(receipt),commit)
run('git','push','origin',ref+':'+ref)
