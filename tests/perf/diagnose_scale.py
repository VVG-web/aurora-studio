import argparse
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from web_100k import rss_bytes, windows_peak


RSS_LIMIT = 200_000_000
BODY = b'x' * 4095 + b'\n'
ASSET = b'x' * 1024
ASSETS = [f'a{i}.pdf' for i in range(5)]
MANIFEST = json.dumps({'version': 2, 'assets': {name: {'stored': 'copy', 'bytes': len(ASSET)}
                                                 for name in ASSETS}}).encode()


def sample(command, cwd, scratch, name, expected, timeout=180):
    out, timing = scratch / (name + '.out'), scratch / (name + '.time')
    start = time.monotonic()
    with out.open('wb') as stdout, timing.open('wb') as stderr:
        prefix = [] if os.name == 'nt' else ['/usr/bin/time', '-l']
        with subprocess.Popen([*prefix, sys.executable, '-B', *command], cwd=cwd,
                              stdout=stdout, stderr=stderr, start_new_session=os.name != 'nt') as proc:
            try:
                rc = proc.wait(timeout)
                if os.name == 'nt':
                    peak = windows_peak(int(proc._handle))
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    if os.name == 'nt':
                        proc.kill()
                    else:
                        os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                raise SystemExit(f'{name}: watchdog {timeout}s, {out.stat().st_size} output bytes; no RSS receipt') from None
    if os.name != 'nt':
        match = re.search(rb'(\d+)\s+maximum resident set size', timing.read_bytes())
        peak = int(match[1]) if match else 0
    if rc not in expected or not peak:
        raise SystemExit(f'{name}: unexpected exit or missing RSS (rc={rc})')
    metrics = dict(rc=rc, rss_bytes=peak, wall_s=round(time.monotonic()-start, 3),
                   stdout_bytes=out.stat().st_size)
    print(json.dumps(dict(stage=name, **metrics)), flush=True)
    return out, metrics


def read_tree(output):
    pages = assets = broken = 0
    digest = hashlib.sha256()
    last = bad = ''
    with output.open(encoding='utf-8') as lines:
        for line in lines:
            if '/index.md  id=' in line:
                pages += 1
                last = line.split('  id=', 1)[0]
                digest.update(last.encode() + b'\n')
            elif line.startswith('   _files/'):
                assets += 1
            elif line.startswith('   ⚠ manifest:'):
                broken += 1
                manifest = last.removesuffix('/index.md') + '/_files/manifest.json'
                if manifest not in line:
                    raise SystemExit('Broken manifest warning omitted the expected relative path')
                bad = last
    return pages, assets, broken, last, bad, digest.hexdigest()


def create_tree(web, pages):
    identities = hashlib.sha256()
    long_rel = 'a0000/' + '/'.join(f'd{i:02d}-' + 'l' * 58 for i in range(5)) + '/index.md'
    for n in range(pages):
        # The path scanner processes sorted siblings via a LIFO stack: the a-root is late.
        group, child = divmod(n, 100)
        rel = long_rel if n == 0 else f'p{group:04d}' + (f'/c{child:02d}' if child else '') + '/index.md'
        url = f'https://a.test/{n}'
        pid = hashlib.sha256(url.encode()).hexdigest()
        directory = (web / rel).parent
        attachments = directory / '_files'
        attachments.mkdir(parents=True)
        (web / rel).write_bytes(f'---\nid: {pid}\nurl: {url}\nsource_kind: web\nstatus: complete\n---\n'.encode() + BODY)
        (attachments / 'manifest.json').write_bytes(MANIFEST)
        for name in ASSETS:
            (attachments / name).write_bytes(ASSET)
        identities.update(pid.encode())
    return long_rel, identities.hexdigest()


def main():
    if os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted' or sys.platform not in ('darwin', 'win32'):
        raise SystemExit('Only GitHub-hosted Windows and macOS runners may run this profile')
    parser = argparse.ArgumentParser()
    parser.add_argument('kit', type=Path)
    scratch_mib = {1000: 256, 10000: 1024, 100000: 6144}
    parser.add_argument('--pages', type=int, choices=scratch_mib, required=True)
    args = parser.parse_args()
    kit, pages = args.kit.resolve(), args.pages
    free_before = shutil.disk_usage(os.environ['RUNNER_TEMP']).free
    if free_before < scratch_mib[pages] * 1024**2:
        raise SystemExit('Profile refused: insufficient runner scratch capacity')
    try:
        with tempfile.TemporaryDirectory(prefix='aurora-b02-', dir=os.environ['RUNNER_TEMP']) as temp:
            scratch = Path(temp)
            sys.path.insert(0, str(kit / 'tests'))
            from harness import make_project
            root = make_project(scratch)
            config = root / 'aurora.config.yaml'
            with config.open('a', encoding='utf-8') as f:
                f.write('\nsources:\n  - id: Web\n    module: web\n    path: Sources/Web\nweb:\n  pages:\n    - url: https://a.test/\n      depth: 1\n')
            web = root / 'Sources/Web'
            start = time.monotonic()
            long_path, recipe = create_tree(web, pages)
            generation_s = round(time.monotonic()-start, 3)
            generation_rss = rss_bytes()
            print(json.dumps(dict(stage='fixture', pages=pages, assets=pages*5, wall_s=generation_s,
                                  rss_bytes=generation_rss)), flush=True)
            tree_timeout = 1800 if pages == 100000 else 180
            command = [str(kit / 'scripts/web_export.py'), '--diagnose-tree', '--out', str(web)]
            output, clean = sample(command, root, scratch, 'tree-clean', (0,), tree_timeout)
            pc, ac, broken, last, _, order = read_tree(output)
            if (pc, ac, broken) != (pages, pages*5, 0) or not last:
                raise SystemExit('Healthy diagnostic did not match the full synthetic oracle')
            (web / last).parent.joinpath('_files/manifest.json').write_bytes(b'{broken')
            output, damaged = sample(command, root, scratch, 'tree-broken', (2,), tree_timeout)
            pc, ac, broken, tail, bad, damaged_order = read_tree(output)
            if (pc, ac, broken, tail, bad, damaged_order) != (pages, (pages-1)*5, 1, last, last, order):
                raise SystemExit('Broken final manifest was not diagnosed after all expected pages')
            output, paths = sample([str(kit / 'scripts/path_budget.py'), '--full-site', '--json'], root,
                                   scratch, 'full-paths', (1, 2), tree_timeout)
            try:
                report = json.loads(output.read_text(encoding='utf-8'))
            except json.JSONDecodeError:
                raise SystemExit('Full path scan returned no structured report') from None
            print(json.dumps(dict(stage='path-report', files=report['files'], completed=report['walk_completed'],
                                  partial=report['partial'], refused=bool(report['refused']),
                                  incomplete_count=len(report['incomplete']))), flush=True)
            finding = any(f['system_id'] == 'windows' and f['kind'] == 'path' and f['level'] == 'fail'
                          and f['length'] >= len(long_path) for f in report['findings'])
            expected_files = pages*7  # page, manifest, five attachments
            if not (paths['rc'] == 1 and report['walk_completed'] and report['full_site_admitted'] and not report['partial']
                    and not report['unreadable'] and report['files'] == expected_files and finding):
                raise SystemExit('Full path scan did not match the synthetic count or late long-path oracle')
            stages = dict(clean=clean, damaged=damaged, paths=paths)
            print(json.dumps(dict(scope='synthetic AC-5 slice, not full release acceptance', pages=pages,
                                  assets=pages*5, files=report['files'], pages_sha256=recipe,
                                  generation_s=generation_s, generation_rss_bytes=generation_rss,
                                  free_before_bytes=free_before, free_after_bytes=shutil.disk_usage(scratch).free,
                                  path_within_60s=paths['wall_s'] <= 60,
                                  tree_order_sha256=order, stages=stages)))
            if any(value['rss_bytes'] > RSS_LIMIT for value in stages.values()):
                raise SystemExit('At least one measured executable exceeded the 200,000,000 byte RSS budget')
    except OSError as exc:
        raise SystemExit(f'Hosted fixture I/O failed (errno={exc.errno})') from None


if __name__ == '__main__':
    main()
